"""
SWIZ-84
As a developer, I need to interact with a local AI model
so that AI can inform stakeholders without accessing online models.
"""
import json
import os
import subprocess
import time
from pathlib import Path

import pandas as pd
import requests

OLLAMA_EXE = os.getenv("OLLAMA", r"D:\Ollama\ollama.exe")
OLLAMA_HOST = os.getenv("OLLAMA_HOST", "127.0.0.1:11434")
OLLAMA_BASE_URL = f"http://{OLLAMA_HOST}"
OLLAMA_URL = f"{OLLAMA_BASE_URL}/api/generate"
OLLAMA_TAGS_URL = f"{OLLAMA_BASE_URL}/api/tags"
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "").strip()
OLLAMA_STARTUP_TIMEOUT = int(os.getenv("OLLAMA_STARTUP_TIMEOUT", "90"))
OLLAMA_INFERENCE_TIMEOUT = int(os.getenv("OLLAMA_INFERENCE_TIMEOUT", "300"))
OLLAMA_LOG_DIR = Path(os.getenv("RUNNER_TEMP", os.getcwd())) / "ollama-logs"
_OLLAMA_PROCESS = None


def _api_ready():
    try:
        response = requests.get(OLLAMA_TAGS_URL, timeout=3)
        response.raise_for_status()
        return response.json()
    except (requests.exceptions.RequestException, ValueError):
        return None


def initialize_ollama():
    """
    ACCEPTANCE CRITERIA 1
    Initializes the local Ollama server, waits for its API, and verifies
    that the configured local model can generate a response.
    """
    global _OLLAMA_PROCESS

    if not OLLAMA_MODEL:
        raise RuntimeError("OLLAMA_MODEL is not configured.")

    executable = Path(OLLAMA_EXE)
    if not executable.is_file():
        raise RuntimeError(f"Ollama executable was not found: {executable}")

    # Keep server and client pointed at the same local endpoint and model directory.
    env = os.environ.copy()
    env["OLLAMA_HOST"] = OLLAMA_HOST
    env.setdefault("OLLAMA_MODELS", r"D:\Ollama\models")

    data = _api_ready()
    if data is None:
        OLLAMA_LOG_DIR.mkdir(parents=True, exist_ok=True)
        stdout_path = OLLAMA_LOG_DIR / "serve.stdout.log"
        stderr_path = OLLAMA_LOG_DIR / "serve.stderr.log"
        stdout_file = stdout_path.open("a", encoding="utf-8")
        stderr_file = stderr_path.open("a", encoding="utf-8")
        try:
            _OLLAMA_PROCESS = subprocess.Popen(
                [str(executable), "serve"],
                cwd=str(executable.parent),
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except OSError as error:
            stdout_file.close()
            stderr_file.close()
            raise RuntimeError(f"Could not launch Ollama server: {error}") from error
        finally:
            # The child process owns its duplicated handles after Popen returns.
            stdout_file.close()
            stderr_file.close()

        deadline = time.monotonic() + OLLAMA_STARTUP_TIMEOUT
        while time.monotonic() < deadline:
            data = _api_ready()
            if data is not None:
                break
            if _OLLAMA_PROCESS.poll() is not None:
                break
            time.sleep(2)

        if data is None:
            out = stdout_path.read_text(encoding="utf-8", errors="replace")[-8000:] if stdout_path.exists() else ""
            err = stderr_path.read_text(encoding="utf-8", errors="replace")[-8000:] if stderr_path.exists() else ""
            status = _OLLAMA_PROCESS.poll()
            raise RuntimeError(
                f"Ollama API did not start at {OLLAMA_BASE_URL} "
                f"within {OLLAMA_STARTUP_TIMEOUT}s. Server process exit code: {status}. "
                f"stdout log: {stdout_path}\\n{out}\\nstderr log: {stderr_path}\\n{err}"
            )

    model_names = {
        item.get("name", "")
        for item in data.get("models", [])
        if item.get("name")
    }
    accepted_names = {OLLAMA_MODEL, f"{OLLAMA_MODEL}:latest"}
    if not model_names.intersection(accepted_names):
        raise RuntimeError(
            f'Ollama is running, but model "{OLLAMA_MODEL}" is not installed. '
            f"Available models: {sorted(model_names)}. "
            "Install the model on this machine before running this workflow."
        )

    # Test actual generation, not just whether the tags endpoint responds.
    try:
        response = requests.post(
            OLLAMA_URL,
            json={
                "model": OLLAMA_MODEL,
                "prompt": "Reply with exactly: Ollama is working.",
                "stream": False,
            },
            timeout=OLLAMA_INFERENCE_TIMEOUT,
        )
        response.raise_for_status()
        result = response.json()
    except requests.exceptions.RequestException as error:
        raise RuntimeError(f'Ollama inference test failed for "{OLLAMA_MODEL}": {error}') from error
    except ValueError as error:
        raise RuntimeError(f"Ollama returned invalid JSON during inference: {error}") from error

    generated = result.get("response", "").strip()
    if not generated:
        raise RuntimeError(f'Ollama model "{OLLAMA_MODEL}" returned an empty response.')

    print(f"Ollama API ready at {OLLAMA_BASE_URL}.")
    print(f'Local model "{OLLAMA_MODEL}" is available and inference succeeded.')
    print(f"Test response: {generated}")
    return True


def verify_ollama():
    """Backward-compatible verification entry point."""
    return initialize_ollama()


def query_ollama(initiative_data, prompt, timeout=OLLAMA_INFERENCE_TIMEOUT):
    """
    ACCEPTANCE CRITERIA 2
    Queries the configured local Ollama model using initiative data and a prompt.
    """
    initialize_ollama()

    data = {}
    for key, value in initiative_data.items():
        if pd.isna(value):
            continue
        data[key] = value

    data_str = "\n".join(f"{key}: {value}" for key, value in data.items())
    full_prompt = f"{prompt.strip()}\n\nInitiative data:\n{data_str}"

    try:
        response = requests.post(
            OLLAMA_URL,
            json={"model": OLLAMA_MODEL, "prompt": full_prompt, "stream": False},
            timeout=timeout,
        )
        response.raise_for_status()
        result = response.json()
        summary = result.get("response", "").strip()
        if not summary:
            raise RuntimeError(f'Ollama model "{OLLAMA_MODEL}" returned an empty response.')
        return summary
    except requests.exceptions.ConnectionError as error:
        raise RuntimeError(f"Could not connect to Ollama at {OLLAMA_BASE_URL}: {error}") from error
    except requests.exceptions.Timeout as error:
        raise RuntimeError(f'Request to Ollama model "{OLLAMA_MODEL}" timed out.') from error
    except requests.exceptions.HTTPError as error:
        raise RuntimeError(f'Ollama returned an HTTP error for "{OLLAMA_MODEL}": {error}') from error
    except (ValueError, json.JSONDecodeError) as error:
        raise RuntimeError(f'Unexpected response format from Ollama model "{OLLAMA_MODEL}": {error}') from error
