"""The lister with a scripted model, on throwaway repositories. Each case is a way entries went missing.
It needs what the pinned release installs, so it runs in the `core-compatibility` CI job."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
try:
    import repo_interface as lister
except ModuleNotFoundError as missing:
    raise unittest.SkipTest(f"{missing.name} is not installed") from missing

FILLER = "nothing here\n" * 30_000


class Scripted:
    """Lists every `serve <path>` and `call <path>` line it is given, and picks the rows and files it is told to."""

    def __init__(
        self,
        rows=("serve_route", "call_url"),
        shared=(),
        whole=(),
        broken=lambda text: False,
        cut=0,
        reword=lambda entry: entry,
    ):
        self.rows, self.shared, self.whole, self.broken, self.cut, self.reword = (
            rows,
            shared,
            whole,
            broken,
            cut,
            reword,
        )
        self.read, self.asked = [], []

    def bind_tools(self, tools, **_):
        return SimpleNamespace(
            with_retry=lambda **_: SimpleNamespace(invoke=lambda messages: self.answer(tools, messages))
        )

    def answer(self, tools, messages):
        def say(args=None, ended="stop"):
            return SimpleNamespace(
                tool_calls=[{"args": args}] if args is not None else [],
                usage_metadata=None,
                response_metadata={"finish_reason": ended},
            )

        self.asked.append(getattr(tools[0], "__name__", "tools"))
        if tools == [lister.Survey]:
            page = messages[1].content
            numbers = [int(n) for n, name in re.findall(r"^(\d+)\. \S+ (\S+),", page, re.M) if name in self.rows]
            return say(
                {
                    "rows": [*numbers, 9999],
                    "shared": list(self.shared),
                    "whole": list(self.whole),
                }
            )
        if tools != [lister.Entries]:
            return say()
        text = messages[1][1]
        if self.broken(text):
            raise ConnectionError
        if self.cut and len(text) > self.cut:
            return say({}, "length")
        self.read.append(text)
        entries, file = [], ""
        for line in text.splitlines():
            if line.startswith("=== "):
                file = line[4:]
            elif found := re.search(r'^(\d+): .*?(serve_route|call_url)\("([^"]+)"', line):
                entries.append(
                    {
                        "role": "offers" if found[2] == "serve_route" else "uses",
                        "kind": "http",
                        "key": f"GET {found[3]}",
                        "file": file,
                        "line": int(found[1]),
                    }
                )
            elif found := re.search(r'^(\d+):\s+"(dep-\w+)"', line):
                entries.append(
                    {
                        "role": "uses",
                        "kind": "package",
                        "key": f"npm:{found[2]}",
                        "file": file,
                        "line": int(found[1]),
                    }
                )
        return say({"entries": [*map(self.reword, entries), {"kind": "not an entry"}]})


def repository(tmp_path: Path) -> SimpleNamespace:
    def git(*args):
        return subprocess.run(
            [
                "git",
                "-C",
                str(tmp_path),
                "-c",
                "user.name=t",
                "-c",
                "user.email=t@t",
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(**_):
        git("add", "-A")
        git("commit", "-qm", "c", "--allow-empty")

    def write(path, text):
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)

    git("init", "-q")
    write("filler.txt", FILLER)
    return SimpleNamespace(root=tmp_path, git=git, commit=commit, write=write)


def run(repo, previous=None, **script):
    repo.commit()
    chat = Scripted(**script)
    document = lister.list_interface(lister.Repository(repo.root), previous, lister.Model(lambda: chat))
    return document, chat


def keys(document):
    return {e["key"]: [(s["file"], s["line"]) for s in e["sites"]] for e in document["entries"]}


class ListerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.repo = repository(Path(directory.name))

    def test_every_place_of_a_picked_expression_is_listed(self):
        self.repo.write("a.py", 'x\nserve_route("/orders")\n')
        self.repo.write("ünï code.py", 'call_url("/pay")\n')
        document, _ = run(self.repo)
        assert keys(document) == {
            "GET /orders": [("a.py", 2)],
            "GET /pay": [("ünï code.py", 1)],
        }
        assert document["left_out"] == []
        assert document["survey"]["expressions"] == [".py call_url", ".py serve_route"]

    def test_an_unchanged_commit_asks_nothing_and_an_update_reads_only_what_changed(
        self,
    ):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        self.repo.write("b.py", 'call_url("/pay")\n')
        first, _ = run(self.repo)
        assert run(self.repo, first)[1].asked == []
        self.repo.write("b.py", 'call_url("/pay")\ncall_url("/refund")\n')
        second, chat = run(self.repo, first)
        assert set(keys(second)) == {"GET /orders", "GET /pay", "GET /refund"}
        assert [lister.headings(t) for t in chat.read] == [["b.py"]]

    def test_an_edit_keeps_the_other_entries_of_the_file_where_they_moved_to(self):
        entries = [f'  "dep-{n}": "1"' for n in range(60)]
        self.repo.write("svc/list.json", "\n".join(entries) + "\n")
        first, _ = run(self.repo, whole=["svc/list.json"])
        first["survey"]["whole"] = []
        self.repo.write("svc/list.json", "\n".join(["", "", *entries[:30], *entries[31:]]) + "\n")
        second, _ = run(self.repo, first)
        assert len(second["entries"]) == 59
        assert keys(second)["npm:dep-59"] == [("svc/list.json", 61)]

    def test_a_renamed_or_deleted_file_moves_or_drops_its_entries(self):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        self.repo.write("b.py", 'call_url("/pay")\n')
        first, _ = run(self.repo)
        self.repo.git("mv", "a.py", "c.py")
        self.repo.git("rm", "-q", "b.py")
        assert keys(run(self.repo, first)[0]) == {"GET /orders": [("c.py", 1)]}

    def test_a_new_manifest_is_read_whole(self):
        self.repo.write("a/package.json", '  "dep-a": "1"\n')
        first, _ = run(self.repo, whole=["a/package.json"])
        self.repo.write("b/package.json", '  "dep-b": "1"\n')
        assert set(keys(run(self.repo, first)[0])) == {"npm:dep-a", "npm:dep-b"}

    def test_only_the_entries_a_removed_line_names_are_read_again(self):
        self.repo.write("a.py", 'serve_route("/orders/list")\n')
        self.repo.write("b.py", 'serve_route("/users/list")\n')
        self.repo.write("base.py", 'mount("/orders")\nmount("/v2")\n')
        first, _ = run(self.repo, shared=["base.py"])
        self.repo.write("base.py", 'mount("/v2")\n')  # The line that names a.py's route is gone.
        second, chat = run(self.repo, first)
        assert "=== a.py" in "".join(chat.read) and "=== b.py" not in "".join(chat.read)
        self.repo.git("rm", "-q", "base.py")
        third, chat = run(self.repo, second)
        assert keys(third) == keys(first) and "Survey" not in chat.asked

    def test_a_renamed_shared_file_is_still_given_to_every_reader(self):
        self.repo.write("base.py", "".join(f'mount("/v{n}")\n' for n in range(9)))
        first, _ = run(self.repo, shared=["base.py"])
        self.repo.git("mv", "base.py", "core.py")
        second, _ = run(self.repo, first)
        assert second["survey"]["shared"] == ["core.py"]

    def test_a_reader_that_answers_differently_the_second_time_changes_nothing_on_lines_that_did_not(
        self,
    ):
        self.repo.write(
            "a.py",
            'serve_route("/api/orders")\n' + "x\n" * 9 + 'serve_route("/api/users")\n',
        )
        self.repo.write("package.json", '  "dep-a": "1",\n  "dep-b": "1"\n')
        first, _ = run(self.repo, whole=["package.json"])
        self.repo.write(
            "a.py",
            'serve_route("/api/orders")\n'
            + "x\n" * 9
            + 'serve_route("/api/users")\nserve_route("/api/new")\nlog("api")\n',
        )
        self.repo.write("package.json", '  "dep-a": "1",\n  "dep-b": "1",\n  "dep-c": "1"\n')
        # It words every package another way, and finds a route on a line it missed before.
        reworded = lambda e: ({**e, "key": e["key"].replace("npm:", "")} if e["kind"] == "package" else e)
        second, _ = run(self.repo, first, reword=reworded)
        assert set(keys(second)) - set(keys(first)) == {"GET /api/new", "npm:dep-c"}
        assert set(keys(first)) <= set(keys(second))
        self.repo.write(
            "a.py",
            'serve_route("/api/orders")\n' + "x\n" * 9 + 'serve_route("/api/users")\nserve_route("/api/new")\n',
        )
        # Every path has a part the removed line names, and the reader skips them all.
        third, _ = run(self.repo, second, reword=lambda e: {})
        assert keys(third) == keys(second)

    def test_a_method_changed_beside_its_path_is_read(self):
        self.repo.write("a.py", 'x = GET(\n  call_url("/pay")\n)\n')
        first, _ = run(self.repo)
        self.repo.write("a.py", 'x = POST(\n  call_url("/pay")\n)\n')
        second, _ = run(self.repo, first, reword=lambda e: {**e, "key": "POST /pay"})
        assert set(keys(second)) == {"POST /pay"}

    def test_a_prefix_that_is_added_moves_the_routes_under_it(self):
        def under(prefix):
            return lambda e: (
                {**e, "key": e["key"].replace("GET /", f"GET {prefix}/")} if e["file"] != "base.py" else {}
            )

        self.repo.write("a.py", "router = Router()\n" + "x\n" * 9 + 'serve_route("/orders")\n')
        self.repo.write("b.py", 'serve_route("/users")\n')
        self.repo.write("base.py", "app.include(router)\n")
        first, _ = run(self.repo, shared=["base.py"])
        # In a file of its own, only that file's.
        self.repo.write(
            "a.py",
            'router = Router(prefix="/v2")\n' + "x\n" * 9 + 'serve_route("/orders")\n',
        )
        second, chat = run(self.repo, first, reword=under("/v2"))
        assert set(keys(second)) == {"GET /v2/orders", "GET /users"}
        assert 'prefix="/v2"' in chat.read[-1] and "serve_route" in chat.read[-1]
        # In a shared one, any.
        self.repo.write("base.py", 'app.include(\n  router,\n  prefix="/api",\n)\n')
        third, _ = run(self.repo, second, reword=under("/api"))
        assert set(keys(third)) == {"GET /api/orders", "GET /api/users"}
        # A route that is added is no prefix.
        self.repo.write("b.py", 'serve_route("/users")\n' + "x\n" * 9 + 'serve_route("/teams")\n')
        assert len(run(self.repo, third)[1].read) == 1

    def test_a_file_that_was_left_out_is_read_whole_when_it_changes(self):
        self.repo.write("gen.js", "x\n" * 100 + 'call_url("/pay")\n')
        first, _ = run(self.repo, rows=())
        first["left_out"] = ["gen.js"]
        self.repo.git("mv", "gen.js", "made.js")
        second, _ = run(self.repo, first)
        assert set(keys(second)) == {"GET /pay"} and second["left_out"] == []

    def test_a_commit_the_checkout_does_not_have_makes_a_new_list(self):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        first, _ = run(self.repo)
        document, chat = run(self.repo, {**first, "commit": "0" * 40})
        assert set(keys(document)) == {"GET /orders"} and "Survey" in chat.asked

    def test_a_small_repository_is_read_whole_the_first_time_only(self):
        self.repo.write("filler.txt", "")
        self.repo.write("a.py", 'serve_route("/orders")\n')
        self.repo.write("base.py", "v1\n")
        first, chat = run(self.repo)
        assert "=== base.py" in "".join(chat.read)
        # Past the size of a small one, its list is updated like any other.
        self.repo.write("filler.txt", FILLER)
        second, chat = run(self.repo, first, reword=lambda e: {**e, "key": "GET /v1/orders"})
        assert keys(second) == keys(first) and "=== a.py" not in "".join(chat.read)

    def test_what_is_not_read_is_in_the_document(self):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        self.repo.write("b.py", 'call_url("/pay")\n' + "call_url(1)\n" * 3_000)
        with mock.patch.multiple(lister, MAX_BATCHES=1, MAX_AGAIN=0):
            assert "b.py" in run(self.repo)[0]["left_out"]

    def test_a_provider_that_fails_or_never_stops_costing_leaves_no_list(self):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        with self.assertRaises(ConnectionError):
            run(self.repo, broken=lambda text: "=== a.py" in text)
        self.repo.write("a.py", "".join(f'call_url("/pay/x{n}")\n' for n in range(400)))
        with mock.patch.object(lister, "MAX_CALLS", 5), self.assertRaises(RuntimeError):
            run(self.repo, cut=100)

    def test_a_new_kind_of_file_is_read_in_an_update(self):
        first, _ = run(self.repo)
        self.repo.write("deploy/compose.yml", "services:\n  orders:\n    image: acme/orders:1\n")
        assert "3:     image: acme/orders:1" in "".join(run(self.repo, first)[1].read)

    def test_a_review_makes_no_first_list(self):
        self.repo.write("a.py", 'serve_route("/orders")\n')
        first, _ = run(self.repo)
        previous, output = self.repo.root / "last.json", self.repo.root / "out.json"
        for unusable in ({**first, "version": 0}, {**first, "commit": "0" * 40}):
            previous.write_text(json.dumps(unusable))
            arguments = [
                str(self.repo.root),
                str(output),
                "--previous",
                str(previous),
                "--update-only",
            ]
            with mock.patch.object(lister, "start_model", side_effect=AssertionError):
                assert lister.main(arguments) == 1
        assert not output.exists()

    def test_an_answer_that_was_cut_off_is_asked_for_in_halves(self):
        self.repo.write("a.py", "".join(f'call_url("/pay/x{n}")\n' for n in range(400)))
        document, _ = run(self.repo, cut=4_000)
        assert len(document["entries"]) == 400 and document["left_out"] == []

    def test_a_path_that_was_not_resolved_is_no_entry_but_is_reported(self):
        self.repo.write("a.py", 'call_url("/${base}/pay")\nserve_route("/orders/{id}")\n')
        document, _ = run(self.repo)
        assert set(keys(document)) == {"GET /orders/{}"} and document["left_out"] == ["a.py"]

    def test_a_file_on_one_line_is_read_to_its_end(self):
        self.repo.write("api.json", "x" * 5_000 + "THE END")
        assert "THE END" in "".join(run(self.repo, whole=["api.json"])[1].read)

    def test_links_and_secrets_never_reach_the_model(self):
        self.repo.write(".env", "TOKEN=hunter2\n")
        (self.repo.root / "config.py").symlink_to(".env")
        (self.repo.root / "settings").symlink_to(".git")
        self.repo.write("a.py", 'serve_route("/orders")\n')
        hidden = [
            "prod.env",
            ".envrc",
            ".aws/credentials",
            "credentials.json",
            "config/secrets.yml",
            "a.tfvars",
        ]
        for path in hidden:
            self.repo.write(path, "hunter2\n")
        first, chat = run(self.repo, shared=[".env", "config.py"], whole=[*hidden, "settings/config"])
        assert first["survey"]["shared"] == first["survey"]["whole"] == []
        assert "hunter2" not in "".join(chat.read)

    def test_a_password_in_an_address_is_not_recorded(self):
        self.repo.write("a.py", 'call_url("/pay")\n')
        secret = {
            "kind": "queue",
            "key": "amqp:amqp://u:hunter2@host/orders",
            "version": "git+https://hunter2@x.io/a",
        }
        document, _ = run(self.repo, reword=lambda e: {**e, **secret})
        assert document["entries"] and "hunter2" not in json.dumps(document)

    def test_an_action_is_named_by_its_path_on_both_sides(self):
        self.repo.write("a.yml", '    # call_url("x")\n    - uses: acme/tools/notify@v2 # call_url("x")\n')
        self.repo.write("notify/action.yml", 'name: Notify # serve_route("x")\n')
        self.repo.write("action.yml", 'name: All # serve_route("x")\n')
        self.repo.write(".github/workflows/release.yml", 'on: workflow_call # serve_route("x")\n')
        document, _ = run(self.repo, reword=lambda e: {**e, "kind": "workflow", "key": "acme/tools"})
        assert set(keys(document)) == {
            "acme/tools",  # A line that names none keeps what the reader said.
            "acme/tools/notify",
            "notify",
            ".",
            ".github/workflows/release.yml",
        }

    def test_a_long_shared_file_does_not_push_out_a_short_one(self):
        self.repo.write("a_router.js", 'route("/x")\n' * 6_000)
        self.repo.write("paths.json", '{"URL_TEAM": "v1/team"}\n')
        self.repo.commit()
        text, cut = lister.Repository(self.repo.root).shared_text(["a_router.js", "paths.json"])
        assert "v1/team" in text and cut == ["a_router.js"] and len(text) <= lister.MAX_SHARED_CHARS

    def test_a_list_of_another_version_is_not_updated(self):
        path = self.repo.root / "interface.json"
        path.write_text(json.dumps({"version": 0}))
        assert lister.previous_list(path) is None
        assert lister.previous_list(None) is None
