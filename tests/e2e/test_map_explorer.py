"""E2E test for Map Explorer: open it, add a layer, open the style editor.

Needs an S3-compatible endpoint (MinIO in CI). Configure it with
E2E_S3_ENDPOINT (default http://localhost:9000), E2E_S3_ACCESS_KEY,
E2E_S3_SECRET_KEY and E2E_S3_BUCKET. When the endpoint isn't usable the
test is skipped, or fails if E2E_S3_ENDPOINT was set explicitly (as in CI).
The bucket is created if missing and the files under
tests/e2e/fixtures/map_explorer are uploaded to it.
"""

import os
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

try:
    from playwright.sync_api import BrowserContext, Page, expect

    PLAYWRIGHT_AVAILABLE = True
except ImportError:
    PLAYWRIGHT_AVAILABLE = False
    BrowserContext = None
    Page = None
    expect = None

from .conftest import REPO_ROOT

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.skipif(not PLAYWRIGHT_AVAILABLE, reason="Playwright not installed"),
]

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "map_explorer"
MAPUTNIK_BUILT = (REPO_ROOT / "web" / "public" / "maputnik" / "index.html").is_file()

S3_ENDPOINT = os.environ.get("E2E_S3_ENDPOINT", "http://localhost:9000")
S3_ACCESS_KEY = os.environ.get("E2E_S3_ACCESS_KEY", "minioadmin")
S3_SECRET_KEY = os.environ.get("E2E_S3_SECRET_KEY", "minioadmin")
S3_BUCKET = os.environ.get("E2E_S3_BUCKET", "e2e-map-explorer")

SEED_SCRIPT = """
import os
from django.contrib.auth import get_user_model
from rest_framework.authtoken.models import Token
from apps.s3.models import S3Connection

user, _ = get_user_model().objects.get_or_create(username="e2e", defaults={"is_staff": True})
token, _ = Token.objects.get_or_create(user=user)
S3Connection.objects.update_or_create(
    owner=user,
    name="E2E MinIO",
    defaults={
        "endpoint": os.environ["E2E_SEED_ENDPOINT"],
        "bucket": os.environ["E2E_SEED_BUCKET"],
        "access_key": os.environ["E2E_SEED_ACCESS_KEY"],
        "secret_key": os.environ["E2E_SEED_SECRET_KEY"],
        "use_ssl": os.environ["E2E_SEED_USE_SSL"] == "1",
        "path_style": True,
        "is_active": True,
    },
)
print("TOKEN=" + token.key)
"""


@pytest.fixture(scope="module")
def s3_bucket() -> str:
    """Upload the sample data to MinIO, or skip if it isn't reachable."""
    import boto3
    from botocore.config import Config
    from botocore.exceptions import BotoCoreError, ClientError

    client = boto3.client(
        "s3",
        endpoint_url=S3_ENDPOINT,
        aws_access_key_id=S3_ACCESS_KEY,
        aws_secret_access_key=S3_SECRET_KEY,
        region_name="us-east-1",
        config=Config(
            s3={"addressing_style": "path"},
            connect_timeout=3,
            read_timeout=10,
            retries={"max_attempts": 1},
        ),
    )
    try:
        try:
            client.head_bucket(Bucket=S3_BUCKET)
        except ClientError:
            client.create_bucket(Bucket=S3_BUCKET)
        for path in sorted(p for p in FIXTURE_DIR.rglob("*") if p.is_file()):
            client.upload_file(str(path), S3_BUCKET, path.relative_to(FIXTURE_DIR).as_posix())
    except (BotoCoreError, ClientError) as exc:
        message = f"S3 endpoint {S3_ENDPOINT} not usable: {exc}"
        # CI sets the endpoint explicitly; there a broken MinIO must fail the run.
        if "E2E_S3_ENDPOINT" in os.environ:
            pytest.fail(message)
        pytest.skip(f"{message} (set E2E_S3_* to run this test)")
    return S3_BUCKET


@pytest.fixture(scope="module")
def auth_token(server_env: dict[str, str], s3_bucket: str) -> str:
    """Create a user, an API token and an S3 connection in the server's DB."""
    endpoint = urlparse(S3_ENDPOINT)
    env = {
        **server_env,
        "E2E_SEED_ENDPOINT": endpoint.netloc,
        "E2E_SEED_BUCKET": s3_bucket,
        "E2E_SEED_ACCESS_KEY": S3_ACCESS_KEY,
        "E2E_SEED_SECRET_KEY": S3_SECRET_KEY,
        "E2E_SEED_USE_SSL": "1" if endpoint.scheme == "https" else "0",
    }
    result = subprocess.run(
        [sys.executable, "manage.py", "shell", "-c", SEED_SCRIPT],
        cwd=REPO_ROOT,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    for line in result.stdout.splitlines():
        if line.startswith("TOKEN="):
            return line.removeprefix("TOKEN=")
    raise AssertionError(f"No token in seed output: {result.stdout!r}")


@pytest.fixture
def explorer_page(context: BrowserContext, auth_token: str) -> Page:
    """A page already logged in (the SPA reads its token from localStorage)."""
    context.add_init_script(f"localStorage.setItem('token', {auth_token!r})")
    return context.new_page()


@pytest.mark.timeout(120)
def test_open_map_explorer_add_layer_and_open_style_editor(
    explorer_page: Page, context: BrowserContext, base_url: str
) -> None:
    page = explorer_page
    page_errors: list[str] = []
    page.on("pageerror", lambda err: page_errors.append(str(err)))

    page.goto(f"{base_url}/?view=map")
    search = page.get_by_placeholder("Search layers to add")
    expect(search).to_be_visible(timeout=30_000)

    # Add the layer from the layers panel's search box.
    with page.expect_response(
        lambda r: "parcels.pmtiles" in r.url and r.status in (200, 206), timeout=30_000
    ):
        search.fill("parcels")
        page.locator("li", has_text="parcels").first.click()

    # Once the source has loaded, the layer row knows its bounds and its saved style.
    expect(page.get_by_role("button", name="Zoom to extent of parcels")).to_be_enabled(
        timeout=30_000
    )
    expect(page.locator("select").filter(has_text="Default style")).to_be_visible()

    # Open the style editor (Maputnik) from the catalogue.
    page.get_by_role("button", name="Catalogue").click()
    with context.expect_page() as new_page_info:
        page.get_by_text("Edit style").first.click()
    editor = new_page_info.value
    editor.wait_for_load_state("domcontentloaded")

    url = urlparse(editor.url)
    assert url.path == "/maputnik/index.html"
    query = parse_qs(url.query)
    assert query["style"][0].startswith("data:application/json")
    assert "cbConnectionId" in query
    assert query["cbStyleKey"][0].endswith("parcels/styles/default.json")

    # Maputnik itself is a git submodule built by `make build-maputnik`, which
    # CI does not run. Check that its UI renders only when the bundle exists.
    if MAPUTNIK_BUILT:
        expect(editor.get_by_text("Layout properties").first).to_be_visible(timeout=30_000)

    assert not page_errors, f"Uncaught page errors: {page_errors}"
