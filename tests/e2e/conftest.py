"""Playwright E2E test configuration and fixtures."""

import os
import subprocess
import sys
import tempfile
import time
from collections.abc import Generator
from pathlib import Path

import pytest

try:
    from playwright.sync_api import Browser, BrowserContext, Page, expect

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    Page = None
    expect = None
    Browser = None
    BrowserContext = None


# Playwright pytest-playwright configuration
@pytest.fixture(scope="session")
def browser_context_args(browser_context_args: dict) -> dict:
    """Configure browser context for all tests."""
    return {
        **browser_context_args,
        "viewport": {"width": 1280, "height": 720},
        "ignore_https_errors": True,
    }


@pytest.fixture(scope="session")
def browser_type_launch_args(browser_type_launch_args: dict) -> dict:
    """Configure browser launch arguments."""
    return {
        **browser_type_launch_args,
        "headless": True,
        "slow_mo": 0,  # Increase for debugging
        # MapLibre needs WebGL; software rendering keeps it working on
        # machines and CI runners without a GPU.
        "args": [
            *browser_type_launch_args.get("args", []),
            "--use-gl=angle",
            "--use-angle=swiftshader",
            "--enable-unsafe-swiftshader",
            "--ignore-gpu-blocklist",
        ],
    }


E2E_PORT = "8888"
# Any valid Fernet key; the testing settings don't fall back to the dev key.
E2E_ENCRYPTION_KEY = "xA5fV3Lnlk9DldyIWpklAVsr1vWQ-1tQ7TsiDQJ6Ou8="
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="session")
def server_env() -> Generator[dict[str, str], None, None]:
    """Environment shared by the E2E server and the scripts that seed it.

    The testing settings use an in-memory database, which the server process
    can't share with the tests, so point both at one SQLite file and create
    its tables up front.
    """
    with tempfile.TemporaryDirectory(prefix="cloudbench-e2e-") as tmp:
        env = os.environ.copy()
        env["DJANGO_SETTINGS_MODULE"] = "cloudbench.settings.testing"
        env["CLOUDBENCH_TEST_DB_PATH"] = str(Path(tmp) / "e2e.sqlite3")
        env["CLOUDBENCH_ENCRYPTION_KEY"] = E2E_ENCRYPTION_KEY
        subprocess.run(
            [sys.executable, "manage.py", "migrate", "--run-syncdb", "--noinput"],
            cwd=REPO_ROOT,
            env=env,
            check=True,
            capture_output=True,
        )
        yield env


@pytest.fixture(scope="session")
def app_server(server_env: dict[str, str]) -> Generator[str, None, None]:
    """Start the application server for E2E tests.

    Starts the Django development server and waits for it to be ready.
    """
    if not PLAYWRIGHT_AVAILABLE:
        pytest.skip("Playwright not installed")

    # Start the server
    env = server_env

    server_process = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "cloudbench.asgi:application",
            "--host",
            "127.0.0.1",
            "--port",
            E2E_PORT,
        ],
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    # Wait for server to start
    base_url = f"http://127.0.0.1:{E2E_PORT}"
    max_retries = 30
    for _ in range(max_retries):
        try:
            import httpx

            response = httpx.get(f"{base_url}/health/", timeout=1)
            if response.status_code == 200:
                break
        except Exception:
            pass
        time.sleep(0.5)
    else:
        server_process.kill()
        pytest.fail("Server failed to start")

    yield base_url

    # Clean up
    server_process.terminate()
    server_process.wait(timeout=5)


@pytest.fixture(scope="session")
def base_url(app_server: str) -> str:
    """Return the base URL for the application.

    Session-scoped to match the pytest-base-url fixture it overrides, whose
    session-scoped _verify_url depends on it.
    """
    return app_server


@pytest.fixture
def authenticated_page(page: Page, base_url: str) -> Page:
    """Return a page with any required authentication."""
    # For now, no authentication is required
    return page
