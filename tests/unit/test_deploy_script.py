"""deploy/pilot.sh, only ever as --dry-run, in a throwaway repository with made-up
settings. Fake gcloud, docker and neon commands note any call that gets through."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "pilot.sh"
PRODUCTION, TEST = "example-prod", "example-test"
REVISION = "pilot-web-00010-abc"
JOBS = ("crawl", "analyze-1", "analyze-2", "analyze-3", "pilot-check")
IMAGES = ("crawl", "pilot", "analyze", "web", "backup")
ADDRESS = "somebody@mail.example"

pytestmark = pytest.mark.skipif(not Path("/bin/bash").exists() or shutil.which("git") is None,
                                reason="needs bash and git")


def settings(project, **more):
    values = {"PROJECT": project, "GOOGLE_CLIENT_ID": f"client-{project}",
              "BASE_URL": f"https://{project}.example", **more}
    return "".join(f"{name}={value}\n" for name, value in values.items())


class Checkout:
    def __init__(self, root: Path):
        self.root, self.calls = root / "repo", root / "calls"
        fakes = root / "bin"
        (self.root / "deploy").mkdir(parents=True)
        fakes.mkdir()
        for name in ("gcloud", "docker", "neon", "curl"):
            (fakes / name).write_text(f'#!/bin/sh\necho "{name} $*" >> "{self.calls}"\n')
            (fakes / name).chmod(0o755)
        self.env = {"PATH": f"{fakes}:{os.environ['PATH']}", "HOME": str(root)}
        shutil.copy(SCRIPT, self.root / "deploy" / "pilot.sh")
        shutil.copytree(SCRIPT.parent / "alerts", self.root / "deploy" / "alerts")
        (self.root / ".gitignore").write_text("*.env\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.git("-c", "user.name=T", "-c", "user.email=t@t.example", "commit", "-qm", "x")
        self.tag = self.git("rev-parse", "--short", "HEAD").strip()
        self.write("pilot", settings(PRODUCTION))
        self.write("test", settings(TEST, FAKE_AUTHORS_URL="https://fake.example"))

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.root, env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def write(self, name, text):
        (self.root / "deploy" / f"{name}.env").write_text(text)

    def run(self, *args, root=None, **env):
        done = subprocess.run(["/bin/bash", str((root or self.root) / "deploy" / "pilot.sh"), "--dry-run", *args],
                              env={**self.env, **env}, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        assert not self.calls.exists(), self.calls.read_text()  # a dry run runs nothing
        return done

    def ok(self, *args, **more):
        done = self.run(*args, **more)
        assert done.returncode == 0, done.stderr
        return done.stdout

    def refused(self, *args, **more):
        done = self.run(*args, **more)
        assert done.returncode == 2, done.stdout + done.stderr
        assert not [line for line in done.stdout.splitlines() if line.startswith("+")]
        assert done.stderr.strip()
        return done.stderr


@pytest.fixture
def repo(tmp_path):
    return Checkout(tmp_path)


def commands(output):
    return [line for line in output.splitlines() if line.startswith("+")]


class TestChoosing:
    @pytest.mark.parametrize("args", [("deploy",), ("--env", "deploy"), ("--env", "prod", "deploy"),
                                      ("--env",), ("--env", "test")])
    def test_an_environment_and_a_command_are_required(self, repo, args):
        repo.refused(*args)

    @pytest.mark.parametrize("command", ["setup", "deploy", "schedule", "alerts", "check", "teardown"])
    @pytest.mark.parametrize("env, mine, other", [("test", TEST, PRODUCTION), ("production", PRODUCTION, TEST)])
    def test_only_that_environments_project_is_touched(self, repo, command, env, mine, other):
        output = repo.ok("--env", env, command)
        assert mine in output and other not in output

    def test_settings_left_in_the_shell_count_for_nothing(self, repo):
        output = repo.ok("--env", "test", "deploy", PROJECT=PRODUCTION, BASE_URL="https://left.example",
                         GOOGLE_CLIENT_ID="left-client", REGION="left-region")
        assert PRODUCTION not in output and "left" not in output

    def test_made_up_sites_left_in_the_shell_dont_reach_production(self, repo):
        assert "FAKE_AUTHORS_URL" not in repo.ok("--env", "production", "deploy",
                                                 FAKE_AUTHORS_URL="https://fake.example")

    @pytest.mark.parametrize("env", ["test", "production"])
    def test_the_same_project_twice_is_refused(self, repo, env):
        repo.write("test", settings(PRODUCTION))
        repo.refused("--env", env, "check")

    def test_a_missing_file_is_named(self, repo):
        (repo.root / "deploy" / "test.env").unlink()
        assert "test.env" in repo.refused("--env", "test", "deploy")

    def test_a_worktree_uses_the_main_checkouts_settings(self, repo, tmp_path):
        repo.git("worktree", "add", "-q", "--detach", str(tmp_path / "older"))
        assert TEST in repo.ok("--env", "test", "deploy", root=tmp_path / "older")


class TestImages:
    def test_build_is_for_test_only(self, repo):
        assert "build" in repo.ok("--env", "test", "build")
        repo.refused("--env", "production", "build")

    def test_promote_copies_the_same_images(self, repo):
        copies = [c for c in commands(repo.ok("--env", "production", "promote")) if "imagetools create" in c]
        assert len(copies) == len(IMAGES)
        for image, copy in zip(sorted(IMAGES), sorted(copies)):
            source = f"us-central1-docker.pkg.dev/{TEST}/pilot/{image}:{repo.tag}"
            target = f"us-central1-docker.pkg.dev/{PRODUCTION}/pilot/{image}:{repo.tag}"
            assert copy.endswith(f"--tag {target} {source}")

    def test_promote_is_for_production_only(self, repo):
        repo.refused("--env", "test", "promote")

    def test_promote_needs_the_test_settings(self, repo):
        (repo.root / "deploy" / "test.env").unlink()
        assert "test.env" in repo.refused("--env", "production", "promote")

    def test_production_never_gets_uncommitted_code(self, repo):
        (repo.root / "deploy" / "new.txt").write_text("x")
        for command in ("promote", "deploy"):
            repo.refused("--env", "production", command)
        assert f"{repo.tag}-dirty" in repo.ok("--env", "test", "deploy")

    @pytest.mark.parametrize("env, kept", [("test", 2), ("production", 5)])
    def test_versions_kept(self, repo, env, kept):
        assert f'"keepCount": {kept}' in repo.ok("--env", env, "setup")


class TestDeploy:
    def test_made_up_sites_are_for_test_only(self, repo):
        assert "FAKE_AUTHORS_URL=https://fake.example" in repo.ok("--env", "test", "deploy")
        repo.write("pilot", settings(PRODUCTION, FAKE_AUTHORS_URL="https://fake.example"))
        assert "FAKE_AUTHORS_URL" in repo.refused("--env", "production", "deploy")

    @pytest.mark.parametrize("command", [("rollback", REVISION), ("check",), ("promote",)])
    def test_they_dont_block_the_way_back(self, repo, command):
        repo.write("pilot", settings(PRODUCTION, FAKE_AUTHORS_URL="https://fake.example"))
        repo.ok("--env", "production", *command)

    def test_traffic_goes_to_the_new_version(self, repo):
        lines = commands(repo.ok("--env", "production", "deploy"))
        deployed = next(i for i, line in enumerate(lines) if "run deploy pilot-web" in line)
        assert any("update-traffic pilot-web" in line and "--to-latest" in line for line in lines[deployed:])

    def test_nothing_of_the_first_pilot_is_named(self, repo):
        output = repo.ok("--env", "production", "teardown")
        for name in ("pilot-crawl ", "pilot-database-url", "pilot-admin-token"):
            assert f"jobs delete {name}" not in output and f"secrets delete {name}" not in output


class TestRollback:
    @pytest.mark.parametrize("env, project", [("test", TEST), ("production", PRODUCTION)])
    def test_the_jobs_go_back_with_the_service(self, repo, env, project):
        lines = commands(repo.ok("--env", env, "rollback", REVISION))
        updated = [line for line in lines if "run jobs update" in line]
        assert [next(j for j in JOBS if f"jobs update {j} " in line) for line in updated] == list(JOBS)
        assert all(f"--project={project}" in line for line in updated)
        assert "jobs/backup" not in "".join(lines) and "update backup" not in "".join(lines)      # older versions have no such image
        assert "update-traffic pilot-web" in lines[-1] and f"--to-revisions={REVISION}=100" in lines[-1]

    @pytest.mark.parametrize("args", [(), ("latest",), ("pilot-web-1;ls",), (REVISION, REVISION)])
    def test_needs_one_revision(self, repo, args):
        repo.refused("--env", "test", "rollback", *args)

    def really(self, repo, image, tags):
        """For real, against a gcloud that answers as Google's does. Returns the result and its calls."""
        fake = repo.root.parent / "bin" / "gcloud"
        fake.write_text(f"""#!/bin/sh
echo "$*" >> "{repo.calls}"
case "$*" in
  "run revisions describe"*) echo "{image}" ;;
  "artifacts docker images list"*) echo "Listing items under project x." >&2; echo "{tags}" ;;
esac
""")
        done = subprocess.run(["/bin/bash", str(repo.root / "deploy" / "pilot.sh"), "--env", "test", "rollback", REVISION],
                              env=repo.env, capture_output=True, text=True, stdin=subprocess.DEVNULL)
        return done, repo.calls.read_text().splitlines()

    @pytest.mark.parametrize("tags", ["78d6722", "78d6722,latest", "latest,78d6722", "latest;78d6722"])
    def test_the_version_is_found_by_its_fingerprint(self, repo, tags):
        """Cloud Run keeps a revision's image as a digest, never the tag it was deployed with."""
        store = f"us-central1-docker.pkg.dev/{TEST}/pilot"
        done, calls = self.really(repo, f"{store}/web@sha256:{'ab' * 32}", tags)
        assert done.returncode == 0, done.stderr
        assert any(f"--filter=version=sha256:{'ab' * 32}" in c and f"{store}/web" in c for c in calls)
        updated = [c for c in calls if c.startswith("run jobs update")]
        assert len(updated) == len(JOBS) and all(c.endswith(":78d6722") for c in updated)
        assert f"--to-revisions={REVISION}=100" in calls[-1]

    @pytest.mark.parametrize("image, tags", [(f"us-central1-docker.pkg.dev/{TEST}/pilot/web@sha256:{'ab' * 32}", ""),
                                             (f"us-central1-docker.pkg.dev/{TEST}/pilot/web@sha256:{'ab' * 32}", "latest"),
                                             (f"us-central1-docker.pkg.dev/{PRODUCTION}/pilot/web@sha256:{'ab' * 32}", "78d6722"), ("", "78d6722")])
    def test_nothing_changes_if_the_version_is_not_found(self, repo, image, tags):
        done, calls = self.really(repo, image, tags)
        assert done.returncode == 1 and done.stderr.strip()
        assert not [c for c in calls if "update" in c]

    def test_other_commands_take_none(self, repo):
        repo.refused("--env", "test", "deploy", REVISION)


class TestBackups:
    def test_the_bucket_is_private_and_forgets_after_28_days(self, repo):
        output = repo.ok("--env", "production", "setup")
        for line in (c for c in commands(output) if "storage buckets create" in c or "storage buckets update" in c):
            for flag in ("--uniform-bucket-level-access", "--public-access-prevention", "--soft-delete-duration=0"):
                assert flag in line
        assert '{"rule": [{"action": {"type": "Delete"}, "condition": {"age": 28}}]}' in output

    def test_the_backups_account_only_adds_copies(self, repo):
        output = "\n".join(repo.ok("--env", "production", c) for c in ("setup", "deploy", "schedule"))
        mine = [c for c in commands(output) if f"--member=serviceAccount:backup@{PRODUCTION}" in c]
        assert [(c.split()[1:4], c.rsplit("--role=", 1)[1]) for c in mine] == [
            (["gcloud", "secrets", "add-iam-policy-binding"], "roles/secretmanager.secretAccessor"),
            (["gcloud", "storage", "buckets"], "roles/storage.objectCreator"),
            (["gcloud", "run", "jobs"], "roles/run.invoker")]

    def test_nobody_else_reads_its_login(self, repo):
        readers = [c for c in commands(repo.ok("--env", "test", "setup")) if "add-iam-policy-binding backup-database-url" in c]
        assert len(readers) == 1 and f"serviceAccount:backup@{TEST}" in readers[0]

    def test_teardown_keeps_the_copies(self, repo):
        output = repo.ok("--env", "test", "teardown")
        assert not [c for c in commands(output) if "storage" in c]
        assert f"gs://{TEST}-backups" in output


class TestSchedule:
    def test_who_calls_what(self, repo):
        clean, back = [c for c in commands(repo.ok("--env", "production", "schedule")) if "scheduler jobs create http" in c]
        address = f"https://{PRODUCTION}.example/internal/cleanup"
        assert f"--uri={address} " in clean and f"--oidc-token-audience={address} " in clean      # the service checks it
        assert f"--oidc-service-account-email=watchdog@{PRODUCTION}." in clean
        assert f"/projects/{PRODUCTION}/locations/us-central1/jobs/backup:run" in back
        assert f"--oauth-service-account-email=backup@{PRODUCTION}." in back


class TestAlerts:
    def test_the_address_is_never_shown(self, repo):
        repo.write("pilot", settings(PRODUCTION, ALERT_EMAIL=ADDRESS))
        done = repo.run("--env", "production", "alerts")
        assert done.returncode == 0 and ADDRESS not in done.stdout + done.stderr and "EMAIL" in done.stdout
        assert "Bearer" not in done.stdout

    def test_each_policy_is_whole(self):
        files = sorted((SCRIPT.parent / "alerts").glob("*.json"))
        assert len(files) == 3
        for file in files:
            policy = json.loads(file.read_text())
            assert policy["notificationChannels"] == ["CHANNEL"] and policy["displayName"] and policy["documentation"]["content"]
            assert file.stem in SCRIPT.read_text()
