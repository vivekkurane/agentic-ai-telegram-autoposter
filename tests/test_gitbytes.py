"""U101: lesson evidence stays byte-exact through real git, with `.gitattributes` = `ledger.json -text` (C-39, C-42a).

Runs against real git in a temporary directory, once with core.autocrlf=true and once with false (plus
core.eol=crlf). Skipped only if git is missing; on the GitHub runner git is always present.
"""
import os
import shutil
import subprocess
import tempfile
import unittest

from autopost import gitops, ledger, ledgerdoc, statefiles
from autopost.ledgerio import digest

GIT = shutil.which("git")
RAW = ('{"slot_id": "lesson:x",\r\n  "kind": "lesson_claim", "lesson_id": "x",\r\n\t"note": "\\u00e9 é 😀  x",'
       ' "note": 1}')
B0 = ("[\n  " + RAW + ",\n  {\"slot_id\": \"2026-12-10-1000-IST\", \"date\": \"2026-12-10\", \"slot\": \"am\", \"status\": \"published\"}\n]\n").encode("utf-8")


LF0 = B0.replace(b"\r\n", b"\n")


def git(cwd, *args, check=True):
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@e", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@e",
               GIT_CONFIG_NOSYSTEM="1", HOME=cwd if os.path.isdir(cwd) else os.getcwd())
    result = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True)
    if check and result.returncode != 0:
        raise AssertionError(f"git {' '.join(args)}: {result.stderr.decode(errors='replace')}")
    return result


def read(path):
    with open(path, "rb") as fh:
        return fh.read()


def write(path, data):
    with open(path, "wb") as fh:
        fh.write(data)


@unittest.skipIf(GIT is None, "needs git (always present on the GitHub runner)")
class ByteExactEvidenceU101(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.bare = os.path.join(self.tmp, "remote.git")
        git(self.tmp, "init", "-q", "--bare", "-b", "main", self.bare)

    def clone(self, name, autocrlf, eol=None):
        path = os.path.join(self.tmp, name)
        git(self.tmp, "clone", "-q", self.bare, path)
        git(path, "config", "core.autocrlf", autocrlf)
        if eol:
            git(path, "config", "core.eol", eol)
        git(path, "checkout", "-q", "-B", "main")
        return path

    def equal3(self, repo, expected=None):
        """C-42a byte equality: working file == HEAD blob bytes, hash-object --no-filters == HEAD blob id (== fixture)."""
        work = read(os.path.join(repo, "ledger.json"))
        blob = git(repo, "show", "HEAD:ledger.json").stdout
        self.assertEqual(work, blob)
        self.assertTrue(gitops.byte_clean(repo))
        if expected is not None:
            self.assertEqual(blob, expected)

    def sequence(self, autocrlf, other, eol=None):
        a = self.clone("a", autocrlf, eol)
        early = self.clone("early", "true")  # an existing laptop clone made before the attribute (step 9a)
        early2 = self.clone("early2", "true")
        # Step 2 (documented, not asserted): no attribute yet.
        write(os.path.join(a, "ledger.json"), B0)
        git(a, "add", "ledger.json")
        git(a, "commit", "-q", "-m", "B0")
        git(a, "push", "-q", "origin", "main")
        for c in (early, early2):
            git(c, "pull", "-q", "origin", "main")
        # Step 3: the attribute.
        write(os.path.join(a, ".gitattributes"), b"ledger.json -text\n")
        git(a, "add", ".gitattributes")
        git(a, "commit", "-q", "-m", "attr")
        self.assertIn(b"text: unset", git(a, "check-attr", "text", "ledger.json").stdout)
        # Step 4: B0 again.
        write(os.path.join(a, "ledger.json"), B0)
        git(a, "add", "ledger.json")
        git(a, "commit", "-q", "--allow-empty", "-m", "B0 again")
        self.assertEqual(git(a, "show", "HEAD:ledger.json").stdout, B0)
        # Step 5: delete and check out.
        os.remove(os.path.join(a, "ledger.json"))
        git(a, "checkout", "--", "ledger.json")
        self.equal3(a, B0)
        # Step 6: loader on both byte sources.
        d1 = ledgerdoc.parse_doc(read(os.path.join(a, "ledger.json")))
        d2 = ledgerdoc.parse_doc(git(a, "show", "HEAD:ledger.json").stdout)
        (m1,), (m2,) = d1.lessons["x"].malformed.values(), d2.lessons["x"].malformed.values()
        self.assertEqual(m1, m2)
        self.assertEqual(m1.encode("utf-8"), RAW.encode("utf-8"))
        # Step 7: the save path.
        statefiles.merge_with("HEAD", a, remote=lambda ref, name: git(a, "show", f"{ref}:{name}", check=False).stdout)
        path = os.path.join(a, "ledger.json")
        ledger.save(path, ledger.load(path))
        git(a, "add", "ledger.json")
        git(a, "commit", "-q", "--allow-empty", "-m", "saved")
        self.equal3(a)
        saved = read(path)
        self.assertNotIn(b"\r", saved)  # CRs survive only as escapes inside the stored string
        (m3,) = ledgerdoc.parse_doc(saved).lessons["x"].malformed.values()
        self.assertEqual(digest(m3), digest(m1))
        # Step 8: push; a fresh clone with the other setting.
        git(a, "push", "-q", "origin", "main")
        b = self.clone("b", other)
        self.equal3(b, git(a, "show", "HEAD:ledger.json").stdout)
        (m4,) = ledgerdoc.parse_doc(read(os.path.join(b, "ledger.json"))).lessons["x"].malformed.values()
        self.assertEqual(digest(m4), digest(m1))
        return early, early2

    def test_autocrlf_true(self):
        self.sequence("true", "false")

    def test_autocrlf_false_with_eol_crlf(self):
        self.sequence("false", "true", eol="crlf")

    def test_existing_laptop_clones_9a_to_9e(self):
        # A pure-LF ledger (as in production): an autocrlf=true laptop clone gets CRLF in its working tree.
        a = self.clone("a", "false")
        early = self.clone("early", "true")
        early2 = self.clone("early2", "true")
        write(os.path.join(a, "ledger.json"), LF0)
        git(a, "add", "ledger.json")
        git(a, "commit", "-q", "-m", "LF0")
        git(a, "push", "-q", "origin", "main")
        git(early, "pull", "-q", "origin", "main")
        git(early2, "pull", "-q", "origin", "main")
        # 9a: pull a commit adding only .gitattributes (documented, git-version dependent).
        write(os.path.join(a, ".gitattributes"), b"ledger.json -text\n")
        git(a, "add", ".gitattributes")
        git(a, "commit", "-q", "-m", "attr only")
        git(a, "push", "-q", "origin", "main")
        git(early, "pull", "-q", "origin", "main")
        work, blob = read(os.path.join(early, "ledger.json")), git(early, "show", "HEAD:ledger.json").stdout
        status = git(early, "status", "--porcelain").stdout
        # Documented, not asserted (git-version dependent): CRs left, empty status, differing hashes on git 2.55.
        cr = b"\r"  # outside the f-string: backslashes in f-string expressions only became legal in 3.12 (PEP 701); kept portable
        print(f"\n[U101 9a] git {git(early, '--version').stdout.decode().strip()}: CR work={work.count(cr)} "
              f"blob={blob.count(cr)} status_empty={not status.strip()} bytes_equal={work == blob}")
        # 9e (first half): whenever the working bytes differ from the blob, the C-42b check refuses.
        self.assertEqual(gitops.byte_clean(early), work == blob)
        # 9b: checkout alone (documented). 9c: delete, then checkout.
        git(early, "checkout", "--", "ledger.json")
        os.remove(os.path.join(early, "ledger.json"))
        git(early, "checkout", "--", "ledger.json")
        self.equal3(early, LF0)  # 9c and 9e second half
        # 9d: another clone pulls the attribute together with a ledger change.
        changed = LF0.replace(b"published", b"skipped")
        write(os.path.join(a, "ledger.json"), changed)
        git(a, "add", "ledger.json")
        git(a, "commit", "-q", "-m", "change")
        git(a, "push", "-q", "origin", "main")
        git(early2, "pull", "-q", "origin", "main")
        self.equal3(early2, changed)


if __name__ == "__main__":
    unittest.main()
