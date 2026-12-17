# PyInstaller spec for the desktop app. Build from the repository root:
#   pyinstaller packaging/author_crawler.spec --noconfirm --distpath DIST --workpath WORK
# Output: DIST/Author Crawler.app (onedir, windowed). The browser is not
# bundled; app.install_browser() downloads it on first launch.
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

ROOT = Path(SPECPATH).parent

# Data files that these packages read at run time and that PyInstaller can't see.
datas = []
for package in (
    "crawl4ai",    # its own config files and prompts
    "litellm",     # crawl4ai imports it at start-up; it reads its price list and tokenizers at import
    "fake_useragent",  # data/browsers.jsonl, read when crawl4ai builds its default headers
    "playwright",  # driver/: the Node program and its package that talk to the browser
    "tiktoken_ext",
    "webview",     # the JavaScript that connects the page to Python
    "certifi",     # the CA bundle for the Anthropic API calls
):
    datas += collect_data_files(package, include_py_files=False)
datas += [(str(ROOT / "src" / "author_crawler" / "ui"), "author_crawler/ui")]  # the window's page
datas += [(str(ROOT / "recipes"), "author_crawler/recipes")]  # the built-in awards (config.bundled_recipes_dir)
datas += copy_metadata("keyring")  # keyring finds its backends through its installed metadata

hiddenimports = (
    collect_submodules("tiktoken_ext")  # tiktoken finds encodings by scanning this namespace, so no import names them
    + collect_submodules("litellm.litellm_core_utils.tokenizers")
    + collect_submodules("keyring.backends")  # the system keychain, loaded by name
    + ["author_crawler." + name for name in
       ("crawl", "analyze", "emails", "window_api", "runner", "pipeline", "keychain", "awake", "awards")]
)

a = Analysis(
    [str(ROOT / "packaging" / "run_app.py")],
    pathex=[str(ROOT / "src")],
    datas=datas,
    hiddenimports=hiddenimports,
    excludes=[
        "patchright",  # crawl4ai's optional "undetected" mode; the crawler never uses it (136 MB with its own driver)
        "tkinter", "pytest", "IPython", "matplotlib",
        "boto3", "botocore",  # Amazon's SDK, for litellm features we don't use
        "scipy", "shapely", "trimesh", "networkx", "nltk",
    ],
)

# patchright's own hook adds its driver even though the package is excluded, and
# litellm's proxy server has a website in it. Together about 160 MB.
_UNUSED = ("patchright/", "litellm/proxy/")
a.datas = [entry for entry in a.datas if not entry[0].startswith(_UNUSED)]
a.binaries = [entry for entry in a.binaries if not entry[0].startswith(_UNUSED)]

pyz = PYZ(a.pure)
exe = EXE(
    pyz, a.scripts, [],
    exclude_binaries=True,
    name="Author Crawler",
    console=False,
)
coll = COLLECT(exe, a.binaries, a.datas, name="Author Crawler")
app = BUNDLE(
    coll,
    name="Author Crawler.app",
    bundle_identifier="com.authorcrawler.app",
    info_plist={"NSHighResolutionCapable": True},
)
