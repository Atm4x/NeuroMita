# -*- coding: utf-8 -*-
"""Launcher for the packaged NeuroMita build.

Started by ``libs\\python\\python.exe run.py``. Application dependencies are
materialized transactionally into ``Lib/core``; AI backends are intentionally
excluded and are managed by AI Hub in ``Lib/environment``.
"""
from __future__ import annotations

from contextlib import ExitStack, closing
import hashlib
import importlib.metadata
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8")
    except Exception:
        pass

ROOT = Path(__file__).resolve().parent
PYTHON = Path(sys.executable)
REQ_FILE = ROOT / "requirements.txt"
PYZ = ROOT / "NeuroMita.pyz"
RUNTIME_ROOT = ROOT / "Lib"
CORE_DIR = RUNTIME_ROOT / "core"
BOOTSTRAP_DIR = ROOT / ".bootstrap"
CORE_STATE_FILE = BOOTSTRAP_DIR / "core-state.json"
LEGACY_HASH_FILE = ROOT / ".req_hash"
UV_TARGET = BOOTSTRAP_DIR / "uv"
UV_EXE = UV_TARGET / "bin" / ("uv.exe" if os.name == "nt" else "uv")
CORE_LOCK_FILE = BOOTSTRAP_DIR / "core-install.lock"
EFFECTIVE_REQ_FILE = BOOTSTRAP_DIR / "effective-requirements.txt"
SETTINGS_FILE = ROOT / "Settings" / "settings.json"
STATE_VERSION = 6

_AUDITED_NO_DEPS_REQUIREMENTS = ("num2words2==1.0.20",)
_CORE_ACTIVATION_TIMEOUT_SECONDS = 60.0

os.environ.setdefault("UV_LINK_MODE", "copy")

_RUNTIME_RESERVED_NAMES = frozenset({
    "core",
    "environment",
    "wheel-cache",
    ".staging",
    ".locks",
    ".install-staging",
    ".legacy-runtime",
    "registry.json",
})

_FORBIDDEN_CORE_DISTRIBUTIONS = frozenset({
    "bitsandbytes",
    "ctranslate2",
    "f5-tts",
    "faster-whisper",
    "fish-speech-lib",
    "onnxruntime",
    "onnxruntime-directml",
    "onnxruntime-gpu",
    "torch",
    "torchaudio",
    "torchvision",
    "triton",
    "triton-windows",
    "tts-with-rvc",
    "xformers",
})


def _normalized_distribution_name(value: Any) -> str:
    return str(value or "").strip().lower().replace("_", "-")


def _forbidden_core_distributions(
    distributions: list[dict[str, Any]],
) -> tuple[str, ...]:
    installed = {
        _normalized_distribution_name(item.get("name"))
        for item in distributions
        if isinstance(item, dict)
    }
    return tuple(sorted(installed & _FORBIDDEN_CORE_DISTRIBUTIONS))


def _legacy_runtime_payloads() -> tuple[Path, ...]:
    if not RUNTIME_ROOT.is_dir():
        return ()
    return tuple(
        child
        for child in RUNTIME_ROOT.iterdir()
        if child.name not in _RUNTIME_RESERVED_NAMES
        and not child.name.startswith((".core-", ".legacy-"))
    )


def _cleanup_legacy_runtime_payloads() -> None:
    """Quarantine the old flat ``Lib`` without blocking application startup."""
    payloads = _legacy_runtime_payloads()
    if not payloads:
        return
    log(
        "Изолирую устаревшие пакеты из корня Lib: "
        + ", ".join(path.name for path in payloads)
    )
    quarantine = RUNTIME_ROOT / ".legacy-runtime"
    quarantine.mkdir(parents=True, exist_ok=True)
    moved_any = False
    for path in payloads:
        target = quarantine / path.name
        if target.exists():
            target = quarantine / f"{path.name}.{uuid.uuid4().hex}"
        try:
            os.replace(path, target)
            moved_any = True
        except OSError as exc:
            log(
                "Не удалось переместить устаревший runtime-объект "
                f"'{path.name}': {exc}. Он не входит в sys.path и не мешает запуску; "
                "очистка будет повторена позже."
            )
    if moved_any:
        log(
            "Старый runtime сохранён в Lib/.legacy-runtime и не используется. "
            "Его можно удалить вручную после проверки новых backend/overlay."
        )


def log(msg: str) -> None:
    print(msg, flush=True)


def _base_env() -> dict[str, str]:
    env = os.environ.copy()
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    env.pop("QT_USE_NATIVE_WINDOWS", None)
    env["PYTHONNOUSERSITE"] = "1"
    env["PYTHONSAFEPATH"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_CONFIG_FILE"] = os.devnull
    return env


def run(cmd: list[Any], *, env: dict[str, str] | None = None) -> int:
    log("\n>>> " + " ".join(str(c) for c in cmd))
    return subprocess.run(cmd, cwd=str(ROOT), env=env or _base_env()).returncode


def _normalize_child_exit_code(code: int, *, windows: bool | None = None) -> int:
    value = int(code)
    is_windows = os.name == "nt" if windows is None else bool(windows)
    if is_windows and value > 0x7FFFFFFF:
        signed = value - 0x100000000
        log(
            "NeuroMita завершилась с некорректным отрицательным кодом "
            f"{signed} (0x{value:08X}); launcher вернёт код 1."
        )
        return 1
    if value < 0:
        log(f"NeuroMita завершилась по сигналу или с кодом {value}; launcher вернёт код 1.")
        return 1
    return value


def run_quiet(
    cmd: list[Any],
    *,
    env: dict[str, str] | None = None,
    timeout: float = 60.0,
) -> bool:
    try:
        result = subprocess.run(
            cmd,
            cwd=str(ROOT),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            env=env or _base_env(),
            timeout=max(0.1, float(timeout)),
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


def ensure_pip() -> None:
    pip_command = [str(PYTHON), "-m", "pip", "--version"]
    env = _base_env()

    try:
        result = subprocess.run(
            pip_command,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "Проверка pip во встроенном Python не завершилась за 60 секунд.\n"
            f"Python: {PYTHON}\n"
            "Возможные причины: медленный диск, антивирус/Windows Defender "
            "или зависание встроенного Python."
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            "Не удалось запустить встроенный Python для проверки pip.\n"
            f"Python: {PYTHON}\n"
            f"Системная ошибка: {exc}"
        ) from exc

    if result.returncode == 0:
        version = (result.stdout or "").strip()
        if version:
            log(f"pip доступен: {version}")
        return

    pip_error = (result.stderr or result.stdout or "").strip()
    log("pip не прошёл проверку во встроенном Python. Восстанавливаю через ensurepip...")

    try:
        ensurepip_result = subprocess.run(
            [str(PYTHON), "-m", "ensurepip", "--upgrade"],
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "pip недоступен, а ensurepip не завершился за 60 секунд.\n"
            f"Python: {PYTHON}\n"
            f"Ошибка первоначальной проверки pip: {pip_error or '<нет вывода>'}"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            "pip недоступен и не удалось запустить ensurepip.\n"
            f"Python: {PYTHON}\n"
            f"Ошибка первоначальной проверки pip: {pip_error or '<нет вывода>'}\n"
            f"Системная ошибка: {exc}"
        ) from exc

    if ensurepip_result.returncode != 0:
        ensurepip_error = (ensurepip_result.stderr or ensurepip_result.stdout or "").strip()
        raise RuntimeError(
            "pip не удалось подготовить во встроенном Python.\n"
            f"Python: {PYTHON}\n"
            f"`python -m pip --version` завершился кодом {result.returncode}.\n"
            f"Ошибка pip: {pip_error or '<нет вывода>'}\n"
            f"`python -m ensurepip --upgrade` завершился кодом "
            f"{ensurepip_result.returncode}.\n"
            f"Ошибка ensurepip: {ensurepip_error or '<нет вывода>'}\n"
            "Если указано `No module named ensurepip`, embedded Python "
            "не содержит модуль ensurepip."
        )

    try:
        verify_result = subprocess.run(
            pip_command,
            cwd=str(ROOT),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=60.0,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "ensurepip завершился успешно, но повторная проверка pip "
            "не завершилась за 60 секунд.\n"
            f"Python: {PYTHON}"
        ) from exc
    except OSError as exc:
        raise RuntimeError(
            "ensurepip завершился успешно, но повторно запустить pip не удалось.\n"
            f"Python: {PYTHON}\n"
            f"Системная ошибка: {exc}"
        ) from exc

    if verify_result.returncode != 0:
        verify_error = (verify_result.stderr or verify_result.stdout or "").strip()
        raise RuntimeError(
            "ensurepip завершился успешно, но pip после восстановления "
            "по-прежнему не запускается.\n"
            f"Python: {PYTHON}\n"
            f"Код завершения: {verify_result.returncode}\n"
            f"Ошибка: {verify_error or '<нет вывода>'}"
        )

    version = (verify_result.stdout or "").strip()
    if version:
        log(f"pip восстановлен: {version}")


def ensure_uv() -> bool:
    if UV_EXE.is_file() and run_quiet([str(UV_EXE), "--version"], timeout=3.0):
        return True

    ensure_pip()
    if UV_TARGET.exists():
        try:
            shutil.rmtree(UV_TARGET)
        except OSError as exc:
            log(f"Не удалось очистить повреждённый приватный uv: {exc}. Использую pip.")
            return False

    UV_TARGET.mkdir(parents=True, exist_ok=True)
    log(f"uv не найден, устанавливаю изолированно в: {UV_TARGET}")
    command = [
        str(PYTHON), "-m", "pip", "--isolated", "install",
        "--target", str(UV_TARGET), "--upgrade", "--force-reinstall",
        "--no-warn-script-location", "uv",
    ]
    if run(command) != 0:
        log("Не удалось установить приватный uv. Использую встроенный pip.")
        return False
    return UV_EXE.is_file() and run_quiet([str(UV_EXE), "--version"], timeout=3.0)


def file_hash(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()




def _effective_requirements_hash() -> str:
    return file_hash(REQ_FILE)


def _requirements_match(recorded: object) -> bool:
    raw = REQ_FILE.read_bytes()
    if hashlib.sha256(raw).hexdigest() == recorded:
        return True
    # Existing core-state files store the raw digest from a Windows or Unix checkout.
    lf = raw.replace(b"\r\n", b"\n")
    if b"\r" in lf:
        return False
    crlf = lf.replace(b"\n", b"\r\n")
    if raw not in (lf, crlf):
        return False
    return hashlib.sha256(crlf if raw == lf else lf).hexdigest() == recorded


def _split_audited_no_deps_requirements(text: str) -> tuple[str, tuple[str, ...]]:
    audited_by_name = {
        re.split(r"[<>=!~@\s]", spec, maxsplit=1)[0].lower(): spec
        for spec in _AUDITED_NO_DEPS_REQUIREMENTS
    }
    output: list[str] = []
    found: list[str] = []

    for raw_line in text.splitlines(keepends=True):
        requirement = raw_line.split(" #", 1)[0].strip()
        name = re.split(r"[<>=!~@\s]", requirement, maxsplit=1)[0].lower()
        audited_spec = audited_by_name.get(name)
        if audited_spec is None:
            output.append(raw_line)
            continue
        if requirement.lower() != audited_spec.lower():
            raise RuntimeError(
                f"{name} разрешён с --no-deps только как {audited_spec}; "
                "новую версию необходимо повторно проверить"
            )
        found.append(audited_spec)

    missing = [spec for spec in _AUDITED_NO_DEPS_REQUIREMENTS if spec not in found]
    if missing:
        raise RuntimeError(
            "В requirements.txt отсутствуют проверенные зависимости: " + ", ".join(missing)
        )
    return "".join(output), tuple(found)


def _write_effective_requirements() -> tuple[Path, tuple[str, ...]]:
    text = REQ_FILE.read_text(encoding="utf-8")
    text, no_deps_requirements = _split_audited_no_deps_requirements(text)
    BOOTSTRAP_DIR.mkdir(parents=True, exist_ok=True)
    temp = EFFECTIVE_REQ_FILE.with_name(f".{EFFECTIVE_REQ_FILE.name}.{os.getpid()}.tmp")
    temp.write_text(text, encoding="utf-8", newline="\n")
    os.replace(temp, EFFECTIVE_REQ_FILE)
    return EFFECTIVE_REQ_FILE, no_deps_requirements


def _python_identity() -> dict[str, Any]:
    return {
        "version": list(sys.version_info[:3]),
        "implementation": sys.implementation.name,
        "cache_tag": getattr(sys.implementation, "cache_tag", ""),
        "executable": str(PYTHON.resolve()),
    }


def _distribution_snapshot(target: Path) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for distribution in importlib.metadata.distributions(path=[str(target)]):
        name = str(distribution.metadata.get("Name") or "").strip()
        if not name:
            continue
        files = tuple(distribution.files or ())
        files_complete = True
        for file in files:
            try:
                if not Path(distribution.locate_file(file)).exists():
                    files_complete = False
                    break
            except (OSError, TypeError, ValueError):
                files_complete = False
                break
        probes: set[str] = set()
        top_level = distribution.read_text("top_level.txt") or ""
        for line in top_level.splitlines():
            candidate = line.strip()
            if candidate and candidate.isidentifier():
                probes.add(candidate)
        if not probes:
            for file in distribution.files or ():
                parts = Path(str(file)).parts
                if not parts:
                    continue
                first = parts[0]
                if first.endswith((".dist-info", ".data")) or first.startswith("__pycache__"):
                    continue
                if first.endswith(".py"):
                    probes.add(first)
                elif first.isidentifier():
                    probes.add(first)
        result.append({
            "name": name,
            "version": str(distribution.version or ""),
            "probes": sorted(probes),
            "file_count": len(files),
            "files_complete": files_complete,
        })
    return sorted(result, key=lambda item: item["name"].lower())


def _top_level_snapshot(target: Path) -> list[str]:
    if not target.is_dir():
        return []
    ignored = {"__pycache__", ".neuromita_backends.json"}
    result: list[str] = []
    for child in target.iterdir():
        name = child.name
        if name in ignored or name.endswith((".pyc", ".pyo", ".tmp")):
            continue
        result.append(name)
    return sorted(result, key=str.casefold)


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_temp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    temp = Path(raw_temp)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def _read_core_state() -> dict[str, Any] | None:
    try:
        data = json.loads(CORE_STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


def _probe_exists(target: Path, probe: str) -> bool:
    return (target / probe).exists() or (target / f"{probe}.py").is_file()


def core_is_healthy() -> bool:
    if not REQ_FILE.is_file() or not CORE_DIR.is_dir():
        return False
    state = _read_core_state()
    if not state or state.get("state_version") != STATE_VERSION:
        return False
    if not _requirements_match(state.get("requirements_sha256")):
        return False
    if state.get("python") != _python_identity():
        return False
    expected_top_level = state.get("top_level_entries")
    if not isinstance(expected_top_level, list):
        return False
    if _top_level_snapshot(CORE_DIR) != sorted(
        (str(item) for item in expected_top_level),
        key=str.casefold,
    ):
        return False

    expected = state.get("distributions")
    if not isinstance(expected, list) or not expected:
        return False
    actual_items = _distribution_snapshot(CORE_DIR)
    if not actual_items or any(not bool(item.get("files_complete")) for item in actual_items):
        return False
    if _forbidden_core_distributions(actual_items):
        return False
    actual = {
        _normalized_distribution_name(item["name"]): item
        for item in actual_items
    }
    expected_names = {
        _normalized_distribution_name(item.get("name"))
        for item in expected
        if isinstance(item, dict)
    }
    if set(actual) != expected_names:
        return False
    for item in expected:
        if not isinstance(item, dict):
            return False
        name = _normalized_distribution_name(item.get("name"))
        installed = actual.get(name)
        if not name or installed is None:
            return False
        if str(installed.get("version") or "") != str(item.get("version") or ""):
            return False
        if int(installed.get("file_count") or 0) != int(item.get("file_count") or 0):
            return False
        probes = item.get("probes")
        if isinstance(probes, list) and probes and not any(
            _probe_exists(CORE_DIR, str(probe)) for probe in probes
        ):
            return False
    return True


def _read_lock_pid() -> int | None:
    try:
        text = CORE_LOCK_FILE.read_text(encoding="ascii", errors="ignore")
    except OSError:
        return None
    for token in text.split():
        if not token.startswith("pid="):
            continue
        try:
            pid = int(token.partition("=")[2])
        except ValueError:
            return None
        return pid if pid > 0 else None
    return None


def _process_is_alive(pid: int | None) -> bool:
    if pid is None:
        return False
    if pid == os.getpid():
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        # Windows reports access denied for protected, but alive, processes.
        if getattr(exc, "winerror", None) == 5:
            return True
        return False
    return True


class _CoreInstallLock:
    def __init__(self, *, timeout: float = 900.0, stale_after: float = 1800.0) -> None:
        self.timeout = max(1.0, float(timeout))
        # Retained for compatibility. Kernel locks are released on process exit,
        # therefore stale lock-file deletion is no longer required.
        self.stale_after = max(self.timeout, float(stale_after))
        self._fd: int | None = None

    @staticmethod
    def _try_lock(fd: int) -> bool:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            try:
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                return True
            except OSError:
                return False

        import fcntl

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False

    @staticmethod
    def _unlock(fd: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            return

        import fcntl

        fcntl.flock(fd, fcntl.LOCK_UN)

    def __enter__(self) -> "_CoreInstallLock":
        BOOTSTRAP_DIR.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + self.timeout
        self._fd = os.open(CORE_LOCK_FILE, os.O_CREAT | os.O_RDWR, 0o600)
        if os.fstat(self._fd).st_size == 0:
            os.write(self._fd, b"\0")
        while True:
            if self._try_lock(self._fd):
                os.ftruncate(self._fd, 0)
                os.lseek(self._fd, 0, os.SEEK_SET)
                os.write(self._fd, f"pid={os.getpid()} time={time.time()}\n".encode("ascii"))
                os.fsync(self._fd)
                return self
            if time.monotonic() >= deadline:
                os.close(self._fd)
                self._fd = None
                raise TimeoutError("Истекло время ожидания другой установки core")
            time.sleep(0.25)

    def __exit__(self, *_exc: Any) -> None:
        if self._fd is not None:
            try:
                self._unlock(self._fd)
            except OSError:
                pass
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None


def install_requirements(target: Path | None = None) -> bool:
    """Materialize main-process dependencies into an explicit target."""
    install_target = Path(target or CORE_DIR)
    install_target.mkdir(parents=True, exist_ok=True)
    log(f"Python: {PYTHON}")
    log(f"Core зависимости: {install_target}")
    log(f"Приватный uv: {UV_TARGET}")

    effective_requirements, no_deps_requirements = _write_effective_requirements()

    if ensure_uv():
        code = run([
            str(UV_EXE), "pip", "install", "-r", str(effective_requirements),
            "--python", str(PYTHON), "--target", str(install_target),
            "--no-cache-dir",
        ])
        if code == 0 and no_deps_requirements:
            code = run([
                str(UV_EXE), "pip", "install", *no_deps_requirements,
                "--python", str(PYTHON), "--target", str(install_target),
                "--no-deps", "--no-cache-dir",
            ])
        if code == 0:
            return True
        log("\nuv не справился, пробую обычный pip...")

    ensure_pip()
    code = run([
        str(PYTHON), "-m", "pip", "--isolated", "install",
        "-r", str(effective_requirements), "--target", str(install_target),
        "--upgrade", "--no-cache-dir",
    ])
    if code != 0:
        return False
    if no_deps_requirements:
        code = run([
            str(PYTHON), "-m", "pip", "--isolated", "install",
            *no_deps_requirements, "--target", str(install_target),
            "--upgrade", "--no-deps", "--no-cache-dir",
        ])
    return code == 0


def _replace_directory_with_retry(
    source: Path,
    target: Path,
    *,
    timeout: float = _CORE_ACTIVATION_TIMEOUT_SECONDS,
) -> None:
    deadline = time.monotonic() + max(0.0, float(timeout))
    first_error: OSError | None = None
    while True:
        try:
            source.replace(target)
            return
        except OSError as exc:
            transient = isinstance(exc, PermissionError) or getattr(exc, "winerror", None) in {
                5,
                32,
                33,
            }
            if not transient:
                raise
            if first_error is None:
                first_error = exc
                log(
                    "Windows временно блокирует активацию core. "
                    f"Повторяю до {timeout:g} секунд: {exc}"
                )
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(
                    f"Не удалось активировать core за {timeout:g} секунд: {exc}"
                ) from first_error
            time.sleep(min(0.25, remaining))


def _activate_core(staging: Path) -> None:
    backup = RUNTIME_ROOT / f".core-backup-{os.getpid()}-{uuid.uuid4().hex}"
    if backup.exists():
        shutil.rmtree(backup, ignore_errors=True)
    try:
        if CORE_DIR.exists():
            _replace_directory_with_retry(CORE_DIR, backup)
        _replace_directory_with_retry(staging, CORE_DIR)
    except BaseException:
        if not CORE_DIR.exists() and backup.exists():
            try:
                _replace_directory_with_retry(backup, CORE_DIR)
            except OSError as rollback_error:
                log(f"Не удалось вернуть предыдущий core после ошибки: {rollback_error}")
        raise
    shutil.rmtree(backup, ignore_errors=True)


def install_core_transactionally() -> bool:
    RUNTIME_ROOT.mkdir(parents=True, exist_ok=True)
    staging = RUNTIME_ROOT / f".core-staging-{os.getpid()}"
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(parents=True, exist_ok=True)
    try:
        if not install_requirements(staging):
            return False
        distributions = _distribution_snapshot(staging)
        if not distributions or any(
            not bool(item.get("files_complete")) for item in distributions
        ):
            log("Установка завершилась с неполными package-файлами — core не активирован.")
            return False
        forbidden = _forbidden_core_distributions(distributions)
        if forbidden:
            log(
                "requirements.txt содержит AI runtime-пакеты, которые должны "
                "устанавливаться через AI Hub в Lib/environment: "
                + ", ".join(forbidden)
            )
            return False
        for item in distributions:
            item.pop("files_complete", None)
        top_level_entries = _top_level_snapshot(staging)
        _activate_core(staging)
        _write_json_atomic(CORE_STATE_FILE, {
            "state_version": STATE_VERSION,
            "requirements_sha256": _effective_requirements_hash(),
            "python": _python_identity(),
            "top_level_entries": top_level_entries,
            "distributions": distributions,
        })
        LEGACY_HASH_FILE.unlink(missing_ok=True)
        return True
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def pywin32_postinstall() -> None:
    candidates = (
        CORE_DIR / "pywin32_postinstall.py",
        PYTHON.parent / "Scripts" / "pywin32_postinstall.py",
    )
    env = _base_env()
    env["PYTHONPATH"] = str(CORE_DIR)
    for script in candidates:
        if script.exists():
            run_quiet([str(PYTHON), "-S", str(script), "-install"], env=env, timeout=20.0)
            break


def ensure_core_ready() -> bool:
    if core_is_healthy():
        _cleanup_legacy_runtime_payloads()
        return True
    try:
        with _CoreInstallLock():
            # Другой launcher мог закончить установку, пока мы ждали lock.
            if core_is_healthy():
                _cleanup_legacy_runtime_payloads()
                return True
            if not install_core_transactionally():
                return False
            pywin32_postinstall()
            if not core_is_healthy():
                return False
            _cleanup_legacy_runtime_payloads()
            return True
    except (OSError, TimeoutError) as exc:
        log(f"Не удалось синхронизировать установку core: {exc}")
        return False


# Filled only by a reviewed test package. Never take executable pins from the profile.
_TEST_PACKAGE_SHA256: str | None = None


def _transition_path(parent: Path, name: str, *, directory: bool = False) -> Path:
    import stat

    path = parent / name
    info = path.lstat()
    if (path.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not (stat.S_ISDIR(info.st_mode) if directory else stat.S_ISREG(info.st_mode) and info.st_nlink == 1)):
        raise ValueError("invalid transition path")
    return path


def _package_digest(folder: Path) -> str:
    """Fingerprint both immutable installations, never the mutable profiles."""
    entries = {}
    pending = [_transition_path(folder, name, directory=True) for name in ("Rust", "Unity")]
    while pending:
        parent = pending.pop()
        for item in parent.iterdir():
            path = _transition_path(parent, item.name, directory=item.is_dir())
            if path.is_dir():
                pending.append(path)
                continue
            with path.open("rb") as stream:
                entries[path.relative_to(folder).as_posix()] = (
                    os.fstat(stream.fileno()).st_size, hashlib.file_digest(stream, "sha256").hexdigest()
                )
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def _confirmed_test_command() -> tuple[str, list[str]] | None:
    with ExitStack() as lifetime:
        return _select_test_command(lifetime)


def _trial_status(saves: Path, world: dict, operation: str) -> str:
    if world == {"mode": "profile"}:
        return "profile"
    fields = {"branch_id", "session_id", "snapshot_id", "sha256", "actor", "scene", "mode"}
    if set(world) != fields or not all(isinstance(v, str) and v for v in world.values()):
        raise ValueError("incomplete trial identity")
    actor = _transition_path(saves, "trial-actor.txt").read_text(encoding="utf-8")
    if actor != world["actor"]:
        raise ValueError("wrong trial actor")
    try:
        answer = _transition_path(saves, "loaded-world.json")
    except FileNotFoundError:
        return "interrupted"
    try:
        if answer.stat().st_size <= 16384 and json.loads(answer.read_bytes()) == dict(world, operation=operation):
            return "loaded"
    except (ValueError, RecursionError):
        pass
    return "mismatch"


def _ask_trial_action(status: str) -> str:
    from ctypes import windll

    if status == "profile":
        message = ("Запускать Rust по умолчанию?\n\nДа — подтвердить переход."
                   "\nНет — вернуться к Python. Обе копии сохранятся."
                   "\nОтмена — выбрать повторный пробный запуск или выйти.")
        title = "NeuroMita · Тестовый переход"
        result = windll.user32.MessageBoxW(None, message, title, 0x223)
        if result == 2:
            repeat = windll.user32.MessageBoxW(None, "Повторить пробный запуск Rust?", title, 0x124)
            return "retry" if repeat == 6 else "cancel"
        return {6: "confirm", 7: "rollback"}.get(result, "cancel")
    if status == "mismatch":
        message = ("Не удалось подтвердить, что игра открыла нужное сохранение.\n\n"
                   "Вернуться к Python? Обе копии останутся на диске.")
        result = windll.user32.MessageBoxW(None, message, "NeuroMita · Восстановление", 0x134)
        return "rollback" if result == 6 else "cancel"
    loaded = status == "loaded"
    question = ("Игра открыла перенесённое сохранение. Продолжить в Rust?" if loaded else
                "Пробный вход в мир не завершён. Повторить попытку?")
    message = (question + "\n\n" + ("Да — запускать Rust по умолчанию." if loaded else
               "Да — снова открыть тестовую версию.") +
               "\nНет — вернуться к Python. Обе копии сохранятся.\nОтмена — решить позже.")
    result = windll.user32.MessageBoxW(None, message, "NeuroMita · Тестовый переход", 0x223)
    return {6: "confirm" if loaded else "retry", 7: "rollback"}.get(result, "cancel")


def _resolve_trial(db, saves: Path, world: dict, operation: str) -> str:
    status = _trial_status(saves, world, operation)
    action = _ask_trial_action(status)
    if action == "cancel":
        raise SystemExit(0)
    if status != _trial_status(saves, world, operation):
        raise ValueError("trial changed during decision")
    if action == "retry" and status in ("interrupted", "profile"):
        return action
    if action != "rollback" and not (action == "confirm" and status in ("loaded", "profile")):
        raise ValueError("invalid trial decision")
    if action == "rollback":
        _validate_original_python()
    phase = "confirmed" if action == "confirm" else "rolled_back"
    changed = db.execute("UPDATE selection SET phase=? WHERE slot=1 AND operation=? AND phase='trial'",
                         (phase, operation))
    if changed.rowcount != 1:
        raise ValueError("stale trial")
    db.commit()
    return action


def _ask_restore_python() -> bool:
    from ctypes import windll

    message = ("Вернуть запуск NeuroMita на Python?\n\n"
               "Откроется прогресс, сохранённый до перехода. Новые записи Rust останутся "
               "в отдельной копии и не перенесутся обратно в Python.")
    return windll.user32.MessageBoxW(None, message, "NeuroMita · Возврат к Python", 0x134) == 6


def _validate_original_python() -> None:
    import zipfile

    _transition_path(ROOT, "requirements.txt")
    with zipfile.ZipFile(_transition_path(ROOT, "NeuroMita.pyz")) as archive:
        if not {"__main__.py", "__main__.pyc"}.intersection(archive.namelist()) or archive.testzip() is not None:
            raise ValueError("invalid original Python application")


def _restore_python(db, operation: str, phase: str) -> None:
    _validate_original_python()
    if not _ask_restore_python():
        raise SystemExit(0)
    _validate_original_python()
    changed = db.execute("UPDATE selection SET phase='rolled_back' WHERE slot=1 AND operation=? AND phase=?",
                         (operation, phase))
    if changed.rowcount != 1:
        raise ValueError("stale restore request")
    db.commit()
    log("Возврат завершён. Откройте NeuroMita обычным способом. Обе копии сохранены.")
    raise SystemExit(0)


def _select_test_command(lifetime: ExitStack, trial: str | None = None, *,
                         interactive: bool = False, restore: str | None = None) -> tuple[str, list[str]] | None:
    if _TEST_PACKAGE_SHA256 is None:
        return None
    try:
        folder = _transition_path(ROOT, "TestTransition", directory=True)
    except FileNotFoundError:
        return None
    import sqlite3

    journal = _transition_path(folder, "selection.sqlite3")
    for suffix in ("-wal", "-shm", "-journal"):
        try:
            _transition_path(folder, journal.name + suffix)
        except FileNotFoundError:
            pass
    db = lifetime.enter_context(closing(sqlite3.connect(journal.as_uri() + "?mode=rw", uri=True, timeout=0)))
    db.execute("PRAGMA trusted_schema=OFF")
    # Reserve the writer until the selected child exits. Closing also releases it on bootstrap failure.
    try:
        db.execute("BEGIN IMMEDIATE")
    except sqlite3.OperationalError as exc:
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_BUSY:
            raise BlockingIOError("test installation is busy") from exc
        raise
    (binding, operation, phase), = db.execute("SELECT binding, operation, phase FROM selection WHERE slot=1")
    if restore is not None:
        if trial is not None or operation != restore or phase not in ("trial", "confirmed"):
            raise ValueError("wrong restore target")
    elif trial is not None:
        if phase != "trial" or trial != operation:
            raise ValueError("wrong trial")
    elif phase in ("original", "rolled_back"):
        return None
    elif phase != "confirmed" and not (interactive and phase == "trial"):
        raise ValueError("unresolved trial")
    if not re.fullmatch("[a-f0-9]{32}", operation):
        raise ValueError("unresolved trial")
    settings = _transition_path(ROOT, "Settings", directory=True)
    marker = json.loads(_transition_path(settings, "distribution.json").read_bytes())
    if (marker.get("schema") != 1 or marker.get("source_repo") != "Atm4x/NeuroMita"
            or marker.get("contour") != "test"):
        raise ValueError("not a test installation")
    record = json.loads(binding)
    identity = record["identity"]
    is_profile = record["scope"] == "profile"
    if (record["schema"] != 1 or identity.get("package_sha256") != _TEST_PACKAGE_SHA256
            or not (is_profile and identity["world"] == {"mode": "profile"}
                    or record["scope"] == "hardcore" and identity["world"]["mode"] == "hardcore")):
        raise ValueError("wrong launch pair")
    try:
        settings_file = _transition_path(settings, "settings.json")
    except FileNotFoundError:
        if not is_profile or identity.get("fresh") is not True:
            raise
    else:
        if json.loads(settings_file.read_bytes()).get("UPDATE_CONTOUR") != "test":
            raise ValueError("not a test profile")
    data = _transition_path(folder, "UserData", directory=True)
    saves = _transition_path(folder, "UnitySaves", directory=True)
    for root in (data, saves):
        if _transition_path(root, "migration-id").read_text(encoding="ascii") != operation:
            raise ValueError("wrong progress root")
    if restore is None:
        _transition_path(data, "timeline.sqlite3")
        if is_profile:
            if any(os.path.lexists(saves / name) for name in ("trial-actor.txt", "loaded-world.json")):
                raise ValueError("unexpected world trial")
        else:
            _transition_path(saves, "user_profile.json")
        if os.path.lexists(data / "telegram-source.sha256"):
            marker = _transition_path(data, "telegram-source.sha256")
            expected = identity.get("telegram_source_sha256")
            if (identity.get("include_telegram") is not True or not isinstance(expected, str)
                    or not re.fullmatch("[a-f0-9]{64}", expected) or marker.stat().st_size != 64
                    or marker.read_bytes() != expected.encode("ascii")):
                raise ValueError("unapproved Telegram source")
    if trial is not None and not is_profile:
        actor = _transition_path(saves, "trial-actor.txt").read_text(encoding="utf-8")
        if not actor or actor != identity["world"]["actor"] or os.path.lexists(saves / "loaded-world.json"):
            raise ValueError("invalid or already answered trial")
    def image_path(component: str, name: str) -> Path | None:
        try:
            parent = _transition_path(folder, component, directory=True)
            return _transition_path(parent, name)
        except FileNotFoundError:
            if restore is None:
                raise
            return None

    engine = image_path("Rust", "neuromita.exe")
    game = image_path("Unity", "NeuroMita.exe")
    # A previous bootstrap can exit while Rune or Unity still owns the profile.
    with ExitStack() as guard:
        if os.name == "nt":
            for image in (engine, game):
                if image is None:
                    continue
                try:
                    guard.enter_context(image.open("r+b", buffering=0))
                except PermissionError as exc:
                    raise BlockingIOError("test package in use or read-only") from exc
        if restore is not None:
            # A damaged Rust package must never be executed or prevent returning to the original app.
            _restore_python(db, operation, phase)
        if engine is None or game is None or _package_digest(folder) != _TEST_PACKAGE_SHA256:
            raise ValueError("changed test package")
        for path, digest in ((engine, identity["engine_sha256"]), (game, identity["unity_sha256"])):
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                    raise ValueError("changed test binary")
        if phase != "trial" or trial is not None:
            return operation, [str(engine), "--data-dir", str(data), "--unity-dir", str(game.parent)]
        decision = _resolve_trial(db, saves, identity["world"], operation)
    # Revalidate after the dialog, including the package hash and child ownership.
    db.close()
    return _select_test_command(lifetime, operation if decision == "retry" else None)


def _launch_selected_test_pair(lifetime: ExitStack, trial: str | None = None, *, restore: str | None = None) -> None:
    try:
        selection = _select_test_command(lifetime, trial, interactive=True, restore=restore)
        if selection is None:
            if trial is not None or restore is not None:
                raise ValueError("no test installation")
            return
        operation, command = selection
        env = _base_env()
        env["NEUROMITA_TEST_OPERATION"] = operation
        env["NEUROMITA_TEST_SAVE_ROOT"] = str(ROOT / "TestTransition" / "UnitySaves")
        code = subprocess.run(command, cwd=Path(command[0]).parent, env=env).returncode
    except BlockingIOError:
        log("Не удалось получить доступ к тестовой установке. Закройте игру и Rune, затем проверьте права на папку.")
        raise SystemExit(1) from None
    except Exception:
        if restore is not None:
            log("Возврат отменён. Проверьте исходную установку Python и соответствие копий. Прогресс сохранён.")
        else:
            log("Не удалось проверить переход. Для возврата откройте TestTransition/Restore-Python.cmd.")
        raise SystemExit(1) from None
    raise SystemExit(_normalize_child_exit_code(code))


def main() -> None:
    trial = restore = None
    request = os.environ.pop("NEUROMITA_LAUNCH_REQUEST", None)
    args = sys.argv[1:]
    if request is not None:
        if args:
            raise SystemExit(1)
        args = request.split(" ")
    if request is not None or args[:1] in (["--test-transition"], ["--restore-python"]):
        if (len(args) != 2 or args[0] not in ("--test-transition", "--restore-python")
                or not re.fullmatch("[a-f0-9]{32}", args[1])):
            raise SystemExit(1)
        if args[0] == "--restore-python":
            restore = args[1]
        else:
            trial = args[1]
    with ExitStack() as lifetime:
        _launch_selected_test_pair(lifetime, trial, restore=restore)
        _launch_python()


def _launch_python() -> None:
    if not PYZ.exists():
        log(f"Не найден {PYZ.name} рядом с run.py — битый или неполный билд.")
        raise SystemExit(1)
    if not REQ_FILE.exists():
        log(f"Не найден {REQ_FILE.name} — невозможно проверить core-зависимости.")
        raise SystemExit(1)

    core_was_healthy = core_is_healthy()
    if not core_was_healthy:
        log("=" * 50)
        log("Core отсутствует, повреждён или устарел: восстанавливаю зависимости...")
        log("=" * 50)
    if not ensure_core_ready():
        log(
            "\nНе удалось подготовить core-зависимости. Проверь подробности выше: "
            "причиной может быть сеть, нехватка места, блокировка файлов или антивирус."
        )
        raise SystemExit(1)
    if core_was_healthy:
        log("Core-зависимости проверены — установка не требуется.")

    env = _base_env()
    env["PYTHONPATH"] = str(CORE_DIR)
    env["NEUROMITA_RUNTIME_ROOT"] = str(RUNTIME_ROOT)
    env["NEUROMITA_CORE_DIR"] = str(CORE_DIR)
    env["NEUROMITA_LIB_DIR"] = str(CORE_DIR)
    env["NEUROMITA_ENVIRONMENT_DIR"] = str(RUNTIME_ROOT / "environment")
    while True:
        log("=" * 50)
        log("Запуск NeuroMita...")
        log("=" * 50)
        # -S prevents packages accidentally left in libs/python/Lib/site-packages
        # from leaking into the application. runtime_bootstrap explicitly loads
        # Lib/core (including its .pth files) before importing app dependencies.
        code = _normalize_child_exit_code(
            run([str(PYTHON), "-S", str(PYZ)], env=env)
        )
        if code == 42:
            log("\nОбновление применено, перезапускаю...")
            if not ensure_core_ready():
                log("Core-зависимости после обновления восстановить не удалось.")
                raise SystemExit(1)
            continue
        raise SystemExit(code)


if __name__ == "__main__":
    main()
