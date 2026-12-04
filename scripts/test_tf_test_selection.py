import contextlib
import io
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path

import tf_test_selection as t

CALLER = "OnePeek/infra/.github/workflows/checks.yml@refs/pull/7/merge"

# A small repository shaped like onepeek-infra: a stack using two modules, an env using the stack, a root reading
# config by an interpolated path, a module reading a script through a path local, and a script importing a sibling.
TREE = {
    "modules/aws/cache/main.tf": 'resource "x" "y" {}\n',
    "modules/aws/cache/tests/a.tftest.hcl": "run \"a\" {}\n",
    "modules/aws/settings/main.tf": textwrap.dedent("""\
        locals {
          ca_scripts = "${path.module}/../../../scripts"
          ca_script  = "${local.ca_scripts}/mint.py"
          ca_req     = "${local.ca_scripts}/req.txt"
          arn        = "${local.bucket_arn}/*"
        }
        """),
    "modules/aws/settings/tests/a.tftest.hcl": "run \"a\" {}\n",
    "modules/aws/obs/main.tf": 'module "inner" {\n  source = "./inner"\n}\n',
    "modules/aws/obs/inner/main.tf": "",
    "modules/aws/obs/tests/a.tftest.hcl": 'variables {\n  c = file("../../../images/collector/c.yaml")\n}\n',
    "modules/aws/unused/main.tf": "",
    "modules/aws/unused/tests/a.tftest.hcl": "",
    "stacks/aws/main.tf": textwrap.dedent("""\
        module "cache" {
          source = "../../modules/aws/cache"
        }
        module "settings" {
          source = "../../modules/aws/settings"
        }
        module "obs" {
          source = "../../modules/aws/obs"
        }
        locals {
          acl = "${path.module}/../../config/egress-acl.${var.env}.yaml"
        }
        """),
    "stacks/aws/tests/a.tftest.hcl": 'variables {\n  config = yamldecode(file("../../config/preprod.yaml"))\n}\n',
    "stacks/aws/tests/fixtures/images.json": "{}",
    "envs/sandbox/main.tf": 'module "stack" {\n  source = "../../stacks/aws"\n}\n',
    "envs/sandbox/tests/a.tftest.hcl": 'variables {\n  images_file = "../../stacks/aws/tests/fixtures/images.json"\n}\n',
    "envs/preprod/main.tf": 'module "stack" {\n  source = "../../stacks/aws"\n}\n',
    "bootstrap/main.tf": 'locals {\n  c = yamldecode(file("${path.module}/../config/${var.environment}.yaml"))\n}\n',
    "bootstrap/tests/a.tftest.hcl": "",
    "scripts/mint.py": "import helper\nimport json\n",
    "scripts/helper.py": "",
    "scripts/req.txt": "",
    "scripts/up.py": "",
    "config/preprod.yaml": "",
    "config/egress-acl.sandbox.yaml": "",
    "config/ci.json": "",
    "images/collector/c.yaml": "",
    "policy/p.yaml": "",
    "docs/a.md": "",
}
ALL = ["bootstrap", "envs/sandbox", "modules/aws/cache", "modules/aws/obs", "modules/aws/settings", "modules/aws/unused",
       "stacks/aws"]
STACK = ["envs/sandbox", "stacks/aws"]


def build(root: Path, tree: dict) -> None:
    for name, text in tree.items():
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(text)


class Select(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        build(self.root, TREE)
        self.graph = t.Graph(self.root)

    def tearDown(self):
        self.tmp.cleanup()

    def pr(self, *changed, caller=CALLER):
        with contextlib.redirect_stderr(io.StringIO()):
            return t.select(self.graph, list(changed), "pull_request", "dev", caller)

    def test_suite_dir_is_the_folder_above_tests(self):
        self.assertEqual(t.suite_dir("modules/aws/cache/tests/a.tftest.hcl"), "modules/aws/cache")
        self.assertEqual(t.suite_dir("stacks/aws/tests/deep/x/a.tftest.hcl"), "stacks/aws")
        self.assertEqual(t.suite_dir("modules/x/a.tftest.hcl"), "modules/x")
        self.assertEqual(t.suite_dir("tests/a.tftest.hcl"), ".")

    def test_a_module_change_runs_its_suite_and_every_suite_using_it(self):
        self.assertEqual(self.pr("modules/aws/cache/main.tf"), ["envs/sandbox", "modules/aws/cache", "stacks/aws"])
        self.assertEqual(self.pr("modules/aws/obs/inner/main.tf"), ["envs/sandbox", "modules/aws/obs", "stacks/aws"])

    def test_a_test_file_change_runs_only_its_suite(self):
        self.assertEqual(self.pr("modules/aws/cache/tests/a.tftest.hcl"), ["modules/aws/cache"])
        self.assertEqual(self.pr("bootstrap/tests/a.tftest.hcl"), ["bootstrap"])

    def test_a_stack_change_runs_the_stack_and_the_env_using_it(self):
        self.assertEqual(self.pr("stacks/aws/main.tf"), STACK)

    def test_files_read_by_path_run_their_readers(self):
        self.assertEqual(self.pr("config/preprod.yaml"), ["bootstrap", "envs/sandbox", "stacks/aws"])
        self.assertEqual(self.pr("config/egress-acl.sandbox.yaml"), ["bootstrap", "envs/sandbox", "stacks/aws"])
        self.assertEqual(self.pr("config/ci.json"), [])  # `${var.environment}.yaml`: a .json is not read
        self.assertEqual(self.pr("images/collector/c.yaml"), ["envs/sandbox", "modules/aws/obs", "stacks/aws"])
        self.assertEqual(self.pr("stacks/aws/tests/fixtures/images.json"), STACK)

    def test_a_path_local_reaches_only_the_files_built_on_it(self):
        settings = ["envs/sandbox", "modules/aws/settings", "stacks/aws"]
        self.assertEqual(self.pr("scripts/mint.py"), settings)
        self.assertEqual(self.pr("scripts/req.txt"), settings)
        self.assertEqual(self.pr("scripts/helper.py"), settings)  # imported by mint.py
        self.assertEqual(self.pr("scripts/up.py"), [])

    def test_a_path_local_with_another_use_reaches_its_whole_folder(self):
        build(self.root, {"modules/aws/settings/extra.tf": 'output "d" {\n  value = local.ca_scripts\n}\n'})
        self.graph = t.Graph(self.root)
        self.assertEqual(self.pr("scripts/up.py"), ["envs/sandbox", "modules/aws/settings", "stacks/aws"])

    def test_a_script_editing_sys_path_reaches_its_folder(self):
        build(self.root, {"scripts/mint.py": "import sys\nsys.path.insert(0, '.')\n"})
        self.assertEqual(self.pr("scripts/up.py"), ["envs/sandbox", "modules/aws/settings", "stacks/aws"])

    def test_unrelated_changes_run_nothing(self):
        self.assertEqual(self.pr("README.md", "docs/a.md", "policy/p.yaml", "envs/preprod/main.tf",
                                 ".github/workflows/sandbox.yml"), [])
        self.assertEqual(self.pr(), [])

    def test_a_directory_prefix_is_not_a_match(self):
        self.assertEqual(self.pr("bootstrap-notes/a.md", "configs/preprod.yaml"), [])

    def test_the_callers_workflow_runs_everything(self):
        self.assertEqual(self.pr(".github/workflows/checks.yml"), ALL)

    def test_an_unreadable_caller_runs_everything(self):
        for caller in ("", "checks.yml", "O/R/.github/workflows/checks.yml"):
            self.assertEqual(self.pr("docs/a.md", caller=caller), ALL, caller)

    def test_terraform_or_test_files_outside_every_unit_run_everything(self):
        for f in (".tflint.hcl", ".terraform-version", "shared/x.tf", "gone/main.tf", "helpers/tests/mock.json",
                  "x.tfvars", "y.tfmock.hcl"):
            self.assertEqual(self.pr(f), ALL, f)

    def test_release_pushes_and_schedules_run_everything(self):
        self.assertEqual(t.select(self.graph, ["README.md"], "pull_request", "release", CALLER), ALL)
        self.assertEqual(t.select(self.graph, [], "push", "", CALLER), ALL)
        self.assertEqual(t.select(self.graph, [], "schedule", "", ""), ALL)
        self.assertEqual(t.select(self.graph, [], "workflow_dispatch", "", ""), ALL)

    def test_an_unknown_module_source_is_unknown(self):
        build(self.root, {"stacks/aws/extra.tf": 'module "m" {\n  source = "../../modules/aws/missing"\n}\n'})
        with self.assertRaises(t.Unknown):
            t.Graph(self.root)

    def test_climbing_out_of_an_interpolation_is_unknown(self):
        build(self.root, {"bootstrap/extra.tf": 'locals {\n  d = "${path.module}/${var.x}/../y"\n}\n'})
        graph = t.Graph(self.root)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(t.select(graph, ["docs/a.md"], "pull_request", "dev", CALLER), ALL)


    def test_a_read_path_built_by_an_expression_runs_everything(self):
        forms = {
            "format": 'x = file(format("%s/../../config/a.yaml", path.module))\n',
            "join": 'x = file(join("/", [path.module, "..", "..", "config", "a.yaml"]))\n',
            "abspath": 'x = file("${abspath(path.module)}/../../config/a.yaml")\n',
            "fileset": 'x = fileset(path.module, "../../config/*.yaml")\n',
            "fileset literal dir": 'x = fileset("${path.module}/..", "*.yaml")\n',
            "call in a literal": 'x = templatefile("${pathexpand("~")}/a.tpl", {})\n',
            "bare path.module": 'x = path.module\n',
            "path.root in a call": 'x = fileexists(trimsuffix(path.root, "/"))\n',
        }
        for name, code in forms.items():
            with self.subTest(name):
                build(self.root, {"bootstrap/extra.tf": code})
                with self.assertRaises(t.Unknown):
                    t.Graph(self.root)
                with contextlib.redirect_stderr(io.StringIO()), contextlib.redirect_stdout(io.StringIO()) as out:
                    self.assertEqual(t.main(["--event", "pull_request", "--base-ref", "dev", "--diff-against", "HEAD",
                                             "--caller-workflow", CALLER, "--root", str(self.root)]), 0)
                self.assertEqual(out.getvalue().split(), ALL)

    def test_the_resolvable_forms_and_comments_still_narrow(self):
        build(self.root, {"bootstrap/extra.tf": '# format() and path.module in a comment\nx = file("${path.module}/../config/a.yaml")\n'
                                                'y = file(local.p)\nz = file(var.f)\n'})
        t.Graph(self.root)  # no Unknown


class Tokens(unittest.TestCase):
    def test_kinds_holes_and_heredocs(self):
        text = 'a = "${path.module}/../x/${var.e}.yaml"\nb = <<-EOT\n  python3 ../../s.py --e "${var.e}"\nEOT\n' \
               'c = "${local.p}/m.py"\nd = "${path.root}/f"\n'
        self.assertEqual(t.tokens(text), [("module", "../x/" + t.HOLE + ".yaml"), ("rel", "../../s.py"),
                                          ("local:p", "m.py"), ("cwd", "f")])

    def test_resolve(self):
        self.assertEqual(t.resolve("modules/aws/x", "../../../config/a.yaml"), "config/a.yaml")
        self.assertIsNone(t.resolve("stacks/aws", "../../../outside"))
        with self.assertRaises(t.Unknown):
            t.resolve("a", t.HOLE + "/../b")


WORKFLOW = Path(__file__).parent.parent / ".github/workflows/terraform-checks.yml"


class Workflow(unittest.TestCase):
    """T210: three test jobs beside `checks`, identical but for SHARD, running this script from the caller's pin."""

    def jobs(self):
        import yaml
        return yaml.safe_load(WORKFLOW.read_text())["jobs"]

    def test_three_test_jobs_identical_but_for_the_shard(self):
        jobs = self.jobs()
        self.assertEqual(sorted(jobs), ["checks", "tests-1", "tests-2", "tests-3"])
        for k in (1, 2, 3):
            self.assertEqual(jobs[f"tests-{k}"]["env"], {"SHARD": f"{k}/3"})
        strip = lambda j: {**j, "env": None}  # noqa: E731
        self.assertEqual(strip(jobs["tests-1"]), strip(jobs["tests-2"]))
        self.assertEqual(strip(jobs["tests-1"]), strip(jobs["tests-3"]))
        self.assertNotIn("strategy", jobs["tests-1"])  # local CI skips a step whose env holds a matrix value
        self.assertNotIn("matrix.", WORKFLOW.read_text())

    def test_the_tests_run_only_in_the_test_jobs_from_the_pinned_script(self):
        jobs = self.jobs()
        self.assertNotIn("terraform -chdir=\"${d}\" test", str(jobs["checks"]))
        run = next(s["run"] for s in jobs["tests-1"]["steps"] if "tf_test_selection.py" in str(s.get("run")))
        self.assertIn("python3 -I _shared/scripts/tf_test_selection.py", run)
        for arg in ('--caller-workflow "${CALLER}"', '--shard "${SHARD}"', '--times "${TIMES}"'):
            self.assertIn(arg, run)
        self.assertIn('-filter=${f}', run)
        self.assertIn('${filters[@]+"${filters[@]}"}', run)  # bash 3.2: an empty array is unbound under set -u
        step = next(s for s in jobs["tests-1"]["steps"] if "tf_test_selection.py" in str(s.get("run")))
        self.assertEqual(step["env"]["CALLER"], "${{ github.workflow_ref }}")


def files_of(root: Path, suite: str, files: list[str]) -> list[str]:
    return [f"{suite}/{f}" for f in (files or t.test_files(root, suite))]


class Shard(unittest.TestCase):
    TREE = {
        **TREE,
        "stacks/aws/tests/b.tftest.hcl": 'run "a" {}\nrun "b" {}\nrun "c" {\n  command = plan\n}\n',
        "stacks/aws/tests/c.tftest.hcl": 'run "a" {}\n' * 9,
        "stacks/aws/tests/d.tftest.hcl": 'run "a" {}\n' * 4,
    }

    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self.root = Path(self.d.name)
        build(self.root, self.TREE)

    def tearDown(self):
        self.d.cleanup()

    def every(self, suites, n, times=None):
        return [f for k in range(1, n + 1) for s, fs in t.shard(self.root, suites, k, n, times) for f in files_of(self.root, s, fs)]

    def test_the_parts_hold_every_chosen_file_once(self):
        suites = t.find_suites(self.root)
        everything = sorted(f"{s}/{f}" for s in suites for f in t.test_files(self.root, s))
        for n in (1, 2, 3, 5, 20):
            got = self.every(suites, n)
            self.assertEqual(sorted(got), everything, n)
            self.assertEqual(len(got), len(set(got)), n)
        self.assertEqual(sorted(self.every(STACK, 3)), sorted(f for f in everything if f.startswith(tuple(s + "/" for s in STACK))))
        self.assertEqual(self.every([], 3), [])

    def test_a_split_suite_lists_its_files_and_a_whole_suite_none(self):
        parts = [dict(t.shard(self.root, ["stacks/aws"], k, 3)) for k in (1, 2, 3)]
        self.assertTrue(all(p.get("stacks/aws") for p in parts), parts)  # 4 files over 3 parts: each part lists files
        self.assertEqual(dict(t.shard(self.root, ["stacks/aws"], 1, 1)), {"stacks/aws": []})

    def test_the_same_input_gives_the_same_split(self):
        suites = t.find_suites(self.root)
        self.assertEqual([t.shard(self.root, suites, k, 3) for k in (1, 2, 3)],
                         [t.shard(self.root, sorted(suites), k, 3) for k in (1, 2, 3)])

    def test_weights_and_measured_times_balance_the_parts(self):
        self.assertEqual(t.weight('run "a" {}\nrun "b" {\n  command = plan\n}\n'), 2.5)
        self.assertEqual(t.weight(""), 1.0)
        # c (9 apply runs) is heaviest by estimate; a measured time makes a the heaviest instead.
        self.assertEqual(t.shard(self.root, ["stacks/aws"], 1, 2), [("stacks/aws", ["tests/c.tftest.hcl"])])
        times = {"stacks/aws/tests/a.tftest.hcl": 500}
        self.assertEqual(t.shard(self.root, ["stacks/aws"], 1, 2, times), [("stacks/aws", ["tests/a.tftest.hcl"])])

    def test_infra_shaped_parts_stay_balanced(self):
        # A big root file (185 s) and many small module suites: no part above 45% of the total.
        tree = {"roots/ci/main.tf": "", "roots/ci/tests/big.tftest.hcl": 'run "a" {}\n' * 41}
        for i in range(12):
            tree[f"modules/m{i}/main.tf"] = ""
            tree[f"modules/m{i}/tests/a.tftest.hcl"] = 'run "a" {}\n' * (3 + i)
        with tempfile.TemporaryDirectory() as d:
            build(Path(d), tree)
            suites = t.find_suites(Path(d))
            loads = []
            for k in (1, 2, 3):
                load = 0.0
                for s, fs in t.shard(Path(d), suites, k, 3):
                    load += t.INIT_SECONDS + sum(t.SECONDS_PER_RUN * t.weight((Path(d) / f).read_text())
                                                 for f in files_of(Path(d), s, fs))
                loads.append(load)
            self.assertLessEqual(max(loads), 0.45 * sum(loads), loads)


class Cli(unittest.TestCase):
    def run_main(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = t.main(list(argv))
        return code, out.getvalue().split(), err.getvalue()

    def test_git_diff_against_the_base(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)

            def git(*a):
                subprocess.run(["git", "-C", d, "-c", "user.email=a@b", "-c", "user.name=a", *a], check=True, capture_output=True)

            git("init", "-q", "-b", "dev")
            build(root, TREE)
            git("add", "-A")
            git("commit", "-qm", "base")
            git("branch", "base")
            (root / "modules/aws/cache/main.tf").write_text("# x\n")
            git("mv", "scripts/up.py", "scripts/up2.py")
            git("add", "-A")
            git("commit", "-qm", "change")
            code, out, _ = self.run_main("--event", "pull_request", "--base-ref", "dev", "--diff-against", "base",
                                         "--caller-workflow", CALLER, "--root", d)
            self.assertEqual((code, out), (0, ["envs/sandbox", "modules/aws/cache", "stacks/aws"]))
            code, out, err = self.run_main("--event", "pull_request", "--base-ref", "dev", "--diff-against", "nope",
                                           "--caller-workflow", CALLER, "--root", d)
            self.assertEqual((code, out), (0, ALL))
            self.assertIn("cannot be read", err)

    def test_an_unreadable_tree_runs_everything(self):
        with tempfile.TemporaryDirectory() as d:
            build(Path(d), {**TREE, "stacks/aws/extra.tf": 'module "m" {\n  source = "../nowhere"\n}\n'})
            code, out, err = self.run_main("--event", "pull_request", "--base-ref", "dev", "--diff-against", "x",
                                           "--caller-workflow", CALLER, "--root", d)
            self.assertEqual((code, out), (0, ALL))
            self.assertIn("every suite runs", err)

    def test_shard_prints_suite_tab_files(self):
        with tempfile.TemporaryDirectory() as d:
            build(Path(d), Shard.TREE)
            (Path(d) / "times.json").write_text('{"stacks/aws/tests/a.tftest.hcl": 500}')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = t.main(["--event", "push", "--root", d, "--shard", "1/2", "--times", "times.json"])
            self.assertEqual((code, out.getvalue()), (0, "stacks/aws\ttests/a.tftest.hcl\n"))
            for bad in ("[1]", '{"a": "x"}', "nope"):
                (Path(d) / "times.json").write_text(bad)
                with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as e:
                    self.assertEqual(t.main(["--event", "push", "--root", d, "--shard", "1/2", "--times", "times.json"]), 0)
                self.assertIn("balanced by estimates", e.getvalue())
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()) as e:
                self.assertEqual(t.main(["--event", "push", "--root", d, "--shard", "1/2", "--times", "missing.json"]), 0)

    def test_a_bad_shard_is_a_usage_error(self):
        for bad in ("0/3", "4/3", "x", "1/0", "1/3/3", "-1/3"):
            with self.assertRaises(SystemExit) as e, contextlib.redirect_stderr(io.StringIO()):
                t.main(["--event", "push", "--shard", bad])
            self.assertEqual(e.exception.code, 2, bad)

    def test_no_suites_is_an_error(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self.run_main("--event", "push", "--root", d)[0], 1)


if __name__ == "__main__":
    unittest.main()
