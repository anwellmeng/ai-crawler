"""The backup job (web/backup.py): stand-ins for pg_dump and pg_restore on the PATH, and a small
server in the place of Google's. What Postgres itself does is tried on the test side."""

import base64
import hashlib
import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from author_crawler.web import backup

SECRET = "p@ss/w:rd%"
URL = "postgresql://dumper:p%40ss%2Fw%3Ard%25@db.example:5433/neon%20db?sslmode=require&channel_binding=require"
LISTING = "".join(f"{n}; 0 {n} TABLE DATA {t} owner\n" for n, t in
                  enumerate(("app users", "app blocks", "app export_digests", "public schema_migrations", "app sites"), 100))
CONTENT = b"PGDMP" + os.urandom(3000)


class Google:
    """Answers the metadata server's and Cloud Storage's calls. `plan`: what uploads get, in turn."""

    def __init__(self, plan=("ok",)):
        self.plan, self.uploads, self.token_status = list(plan), [], 200
        google = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, status, body):
                data = json.dumps(body).encode()
                self.send_response(status)
                if status == 302:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                ok = self.headers.get("Metadata-Flavor") == "Google" and self.path.endswith("/default/token")
                self.reply(google.token_status if ok else 403, {"access_token": "tok-secret"})

            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                google.uploads.append((self.path, dict(self.headers), body))
                what = google.plan.pop(0)
                if what == "drop":
                    self.close_connection = True
                    return self.connection.close()
                if isinstance(what, int):
                    return self.reply(what, {"error": "tok-secret db.example"})
                size, digest = len(body), base64.b64encode(hashlib.md5(body).digest()).decode()
                self.reply(200, {"size": str(size + (what == "short")), "md5Hash": "x" if what == "changed" else digest})

            def log_message(self, *_):
                pass
        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()


@pytest.fixture
def world(tmp_path, monkeypatch):
    """The two tools, which note how they were called, and a way to run the job."""
    tools, notes = tmp_path / "tools", tmp_path / "notes"
    tools.mkdir(), notes.mkdir()
    (tmp_path / "content").write_bytes(CONTENT)
    (tmp_path / "listing").write_text(LISTING)
    (tools / "pg_dump").write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"json.dump([sys.argv, dict(os.environ)], open({str(notes / 'dump')!r}, 'w'))\n"
        f"open(sys.argv[sys.argv.index('--file') + 1], 'wb').write(open({str(tmp_path / 'content')!r}, 'rb').read())\n"
        f"if os.path.exists({str(tmp_path / 'broken')!r}):\n    print('host db.example {SECRET}', file=sys.stderr); sys.exit(1)\n")
    (tools / "pg_restore").write_text(
        f"#!{sys.executable}\nimport json, os, sys\n"
        f"json.dump([sys.argv, dict(os.environ)], open({str(notes / 'restore')!r}, 'w'))\n"
        f"sys.stdout.write(open({str(tmp_path / 'listing')!r}).read())\n")
    for tool in tools.iterdir():
        tool.chmod(0o755)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setenv("PATH", f"{tools}:{os.environ['PATH']}")
    monkeypatch.setenv("TMPDIR", str(scratch))
    monkeypatch.setattr(backup.tempfile, "tempdir", None)
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("BACKUP_BUCKET", "example-backups")

    class World:
        path = tmp_path

        @staticmethod
        def called(tool):
            return json.loads((notes / tool).read_text())

        @staticmethod
        def run(google, capsys):
            code = backup.main(metadata_url=google.url, storage_url=google.url)
            out = capsys.readouterr()
            for private in (SECRET, "db.example", "tok-secret", "dumper", "Traceback"):
                assert private not in out.out + out.err
            assert list(scratch.iterdir()) == []      # no dump is left behind, however it ended
            return code, out.out, out.err
    return World


class TestTheWay:
    def test_a_backup(self, world, capsys):
        google = Google()
        code, out, err = world.run(google, capsys)
        assert (code, err) == (0, "")
        said = json.loads(out)
        assert (said["ok"], said["bytes"], said["tables"]) == (True, len(CONTENT), 5)
        (path, headers, body), = google.uploads
        assert body == CONTENT
        assert path.startswith("/upload/storage/v1/b/example-backups/o?uploadType=media&ifGenerationMatch=0&name=crawler-2")
        assert headers["Authorization"] == "Bearer tok-secret"

    def test_the_password_is_in_no_argument_and_the_session_only_reads(self, world, capsys):
        world.run(Google(), capsys)
        args, env = world.called("dump")
        assert not any(SECRET in a or "p%40ss" in a or "db.example" in a for a in args)
        assert "--enable-row-security" not in args
        assert {k: env[k] for k in ("PGHOST", "PGPORT", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGSSLMODE", "PGCHANNELBINDING")} == {
            "PGHOST": "db.example", "PGPORT": "5433", "PGUSER": "dumper", "PGPASSWORD": SECRET, "PGDATABASE": "neon db",
            "PGSSLMODE": "require", "PGCHANNELBINDING": "require"}
        assert env["PGOPTIONS"] == "-c default_transaction_read_only=on"
        assert "DATABASE_URL" not in env
        assert "PGPASSWORD" not in world.called("restore")[1]


class TestFailures:
    """Each ends with 1 and one line that says where."""

    @pytest.mark.parametrize("plan, uploads", [((503, "ok"), 2), (("drop", "ok"), 2), ((503, 412), 2)])
    def test_one_more_try(self, world, capsys, plan, uploads):
        google = Google(plan)
        assert world.run(google, capsys)[0] == 0
        assert len(google.uploads) == uploads
        assert len({path for path, *_ in google.uploads}) == 1      # the same name, or there could be two

    @pytest.mark.parametrize("plan, words", [((403,), "upload: HTTP 403"), ((412,), "upload: HTTP 412"), ((503, 503), "upload: HTTP 503"),
                                             ((302,), "upload: HTTP 302"), (("short",), "size differs"), (("changed",), "checksum differs")])
    def test_an_upload_that_isnt_certain(self, world, capsys, plan, words):
        code, out, err = world.run(Google(plan), capsys)
        assert (code, out, err.count("\n")) == (1, "", 1)
        assert words in err

    def test_no_token(self, world, capsys):
        google = Google()
        google.token_status = 500
        code, _, err = world.run(google, capsys)
        assert code == 1 and "token: HTTP 500" in err and not google.uploads

    def test_a_dump_that_fails_or_lacks_a_table_is_not_uploaded(self, world, capsys):
        for spoil, words in ((lambda: (world.path / "broken").touch(), "pg_dump: exit status 1"),
                             (lambda: ((world.path / "broken").unlink(), (world.path / "listing").write_text(
                                 LISTING.replace("app blocks", "app blocks_old"))), "app.blocks")):
            spoil()
            google = Google()
            code, out, err = world.run(google, capsys)
            assert (code, out, google.uploads) == (1, "", [])
            assert words in err

    @pytest.mark.parametrize("url", ["", "mysql://u:p@h/d", "postgresql://u:p@h", "postgresql:///d", "postgresql://u:p@h:x/d", "postgresql://u:p@h/d?unknown=1"])
    def test_an_address_it_cannot_use(self, world, capsys, monkeypatch, url):
        monkeypatch.setenv("DATABASE_URL", url)
        google = Google()
        assert world.run(google, capsys)[0] == 1
        assert not google.uploads


def test_options_of_the_address_are_kept():
    env = backup.connection_env("postgresql://u:p@h/d?options=endpoint%3Dabc+x")
    assert env["PGOPTIONS"] == "endpoint=abc+x -c default_transaction_read_only=on"


def test_it_needs_nothing_but_python():
    """The image has none of our dependencies."""
    done = subprocess.run([sys.executable, "-I", "-S", str(Path(backup.__file__))], env={"PATH": ""}, capture_output=True, text=True)
    assert (done.returncode, done.stderr) == (1, "backup failed: DATABASE_URL and BACKUP_BUCKET must be set\n")
