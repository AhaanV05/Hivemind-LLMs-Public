# verifier/sandbox_runner.py
"""
Sandbox runner that executes Python code in an isolated Docker container.
This file only contains helper functions; actual invocation must be done
carefully and with proper Docker setup and resource limits.

**SECURITY NOTICE**:
- Running untrusted code is dangerous. Use container runtime with seccomp and resource limits.
- This is a helper; you must run it in an environment where docker commands are allowed.
"""
import subprocess
import tempfile
import os
import uuid
import shlex
import json

def run_python_in_docker(code: str, timeout: int = 5):
    """
    Writes code to a temporary file and runs it inside a python:3.11-slim docker container.
    Returns (success:bool, stdout, stderr).
    """
    fname = f"/tmp/code_{uuid.uuid4().hex}.py"
    with open(fname, "w") as f:
        f.write(code)

    # docker command: run with read-only filesystem, memory limit, cpu limit
    cmd = f"docker run --rm -v {fname}:/code.py:ro --network none --memory=256m --cpus=0.5 python:3.11-slim timeout {timeout}s python /code.py"
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout+3)
        return True, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return False, "", "TIMEOUT"
    except Exception as e:
        return False, "", str(e)
