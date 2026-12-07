"""The Composer flow: uploads the DAGs of an Asah version to the Composer
environments of the chosen release environments, every gcloud configuration
at the same time. It is separate from releases and only runs when started.
"""

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path

from . import gcloud, health, release

LOGIN_POLL_SECONDS = float(os.environ.get("LDP_LOGIN_POLL_SECONDS", "15"))


def checkout(run, stage_name, ref, worktree):

    # Fetches the requested version from the team's repository into a
    # temporary worktree, so the person's own checkout is left alone, and
    # returns the commit.

    settings = release.settings
    clone = str(Path(settings["asah.checkout"]).expanduser())

    source = matching_remote(clone, settings["asah.repository"])

    if source is None:
        source = f"git@github.com:{settings['asah.repository']}.git"

    fetch = subprocess.run(
        ["git", "-C", clone, "fetch", "--no-tags", source, ref],
        capture_output=True, text=True, timeout=600)

    release.append_log(run, stage_name, f"$ git fetch {source} {ref}\n{fetch.stderr}")

    target = "FETCH_HEAD"

    if fetch.returncode:

        # A short commit hash (as in a tag suffix) cannot be fetched by
        # name, so fetch the repository and look the commit up locally.

        fetch_all = subprocess.run(
            ["git", "-C", clone, "fetch", "--no-tags", source],
            capture_output=True, text=True, timeout=900)

        release.append_log(run, stage_name, f"$ git fetch {source}\n{fetch_all.stderr}")

        target = ref

    commit = release.run_command(
        run, stage_name, ["git", "-C", clone, "rev-parse", "--verify", f"{target}^{{commit}}"]
    ).strip()

    release.run_command(
        run, stage_name,
        ["git", "-C", clone, "worktree", "add", "--detach", str(worktree), commit])

    release.append_log(run, stage_name, f"Using {ref} at {commit[:10]}\n")

    return commit


def configurations_for(environments):
    settings = release.settings

    return [
        name for environment in settings.environments() if environment in environments
        for name in (settings["gcloud.environments"] or {}).get(environment, [])
    ]


def composer_enabled(settings):
    return bool(
        settings["asah.composer_directory"] and settings["asah.composer_script"] and
        settings["gcloud.environments"])


def create_run(environments, ref):
    settings = release.settings

    configurations = configurations_for(environments)

    labels = {"checkout": f"Fetch {ref}", "gcloudLogin": "gcloud login"}
    order = ["gcloudLogin", "checkout"]

    for name in configurations:
        labels[f"dags-{name}"] = f"Upload DAGs to {name}"
        order.append(f"dags-{name}")

    run = {
        "cancelRequested": False,
        "commit": None,
        "configurations": configurations,
        "createdAt": time.time(),
        "environments": environments,
        "error": None,
        "finishedAt": None,
        "id": uuid.uuid4().hex[:8],
        "kind": "composer",
        "ref": ref,
        "stageLabels": labels,
        "stageOrder": order,
        "stages": {name: release.new_stage("gcloud", True) for name in order},
        "status": "running",
    }

    with release.runs_lock:
        release.runs[run["id"]] = run

    release.on_change(run)

    return run


def execute(run):
    worktree = Path(tempfile.mkdtemp(prefix="ldp-releaser-composer-")) / "asah"

    try:
        result = release.run_local_stage(
            run, "gcloudLogin", lambda: wait_for_login(run, "gcloudLogin"))

        # The worktree is temporary, so after a restart the version is
        # fetched again even if it was fetched before.

        if result == "SUCCESS":
            result = release.run_local_stage(
                run, "checkout",
                lambda: release.update_run(
                    run, commit=checkout(run, "checkout", run["ref"], worktree)))

        if result == "SUCCESS":
            pending = [
                name for name in run["configurations"]
                if not release.stage_done(run, f"dags-{name}")
            ]

            if pending:
                activate_configuration(run, f"dags-{pending[0]}", pending[0])

            # One stage per configuration, all at once.

            results = in_parallel(
                pending,
                lambda name: release.run_local_stage(
                    run, f"dags-{name}", lambda: upload(run, f"dags-{name}", name, worktree)))

            result = next((each for each in ("ABORTED", "FAILED") if each in results), "SUCCESS")

        if result == "SUCCESS":
            release.update_run(run, status="success")
        elif result == "ABORTED":
            release.update_run(run, status="aborted")
        else:
            release.update_run(run, status="failed")
    except Exception as exception:
        release.update_run(run, error=str(exception), status="failed")
    finally:
        remove_worktree(run, worktree)
        release.finish(run)


def in_parallel(names, function):

    # Runs function(name) for every name in its own thread and returns the
    # results in order; a failure becomes "FAILED" for that name, and the
    # first one is raised once every thread has finished.

    results = [None] * len(names)
    errors = []

    def work(index, name):
        try:
            results[index] = function(name)
        except Exception as exception:
            results[index] = "FAILED"
            errors.append(exception)

    threads = [
        threading.Thread(daemon=True, target=work, args=(index, name))
        for index, name in enumerate(names)
    ]

    for thread in threads:
        thread.start()

    for thread in threads:
        thread.join()

    if errors and "ABORTED" not in results:
        raise errors[0]

    return results


def matching_remote(clone, repository):
    completed = subprocess.run(
        ["git", "-C", clone, "remote", "-v"], capture_output=True, text=True, timeout=30)

    for line in completed.stdout.splitlines():
        parts = line.split()

        if len(parts) >= 2 and health.origin_matches(parts[1], repository):
            return parts[0]

    return None


def release_step(run, stage_name="composer", environments=None):

    # The Composer DAGs as part of a release, once the rollout is confirmed:
    # the login, the commit that was released, then every configuration of
    # the released environments (or of one environment's branch). After a
    # restart, configurations already done are skipped.

    if environments is None:
        environments = run["releaseEnvironments"]

    if wait_for_login(run, stage_name) == "ABORTED":
        return "ABORTED"

    ref = run["asahCommit"]

    if not ref:
        ref = run["tagSuffix"].rsplit("-", 1)[-1]

    worktree = Path(tempfile.mkdtemp(prefix="ldp-releaser-composer-")) / "asah"

    try:
        commit = checkout(run, stage_name, ref, worktree)

        release.update_run(run, composerCommit=commit)

        pending = [name for name in configurations_for(environments) if name not in run["composerDone"]]

        if pending:
            activate_configuration(run, stage_name, pending[0])

        # All of the environment's configurations at once, in one stage, so
        # each log line says which configuration it comes from.

        done_lock = threading.Lock()

        def upload_one(name):
            result = upload(run, stage_name, name, worktree, prefix=f"[{name}] ")

            if result != "ABORTED":
                with done_lock:
                    release.update_run(run, composerDone=[*run["composerDone"], name])

            return result

        if "ABORTED" in in_parallel(pending, upload_one):
            return "ABORTED"
    finally:
        remove_worktree(run, worktree)

    return None


def problems(settings):
    if not composer_enabled(settings):
        return []

    checkout_path = settings["asah.checkout"]

    if not checkout_path:
        return ["no Asah clone configured; run ./ldp-releaser --setup"]

    clone = Path(checkout_path).expanduser()

    if not (clone / ".git").exists():
        return [f"{clone} is not a git clone of {settings['asah.repository']}"]

    return []


def remove_worktree(run, worktree):
    checkout_path = release.settings["asah.checkout"]

    if checkout_path and worktree.exists():
        subprocess.run(
            ["git", "-C", str(Path(checkout_path).expanduser()), "worktree", "remove",
             "--force", str(worktree)],
            capture_output=True, text=True, timeout=120)

    shutil.rmtree(worktree.parent, ignore_errors=True)


def stream(run, stage_name, command, cwd, environment, prefix=""):

    # Runs the upload script, showing its output live; Cancel stops it.

    process = subprocess.Popen(
        command, cwd=cwd, env=environment, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, bufsize=1)

    def stop_on_cancel():
        while process.poll() is None:
            if run["cancelRequested"]:
                process.terminate()

                return

            time.sleep(0.5)

    threading.Thread(daemon=True, target=stop_on_cancel).start()

    for line in process.stdout:
        release.append_log(run, stage_name, prefix + line)

    return process.wait()


def upload(run, stage_name, name, worktree, prefix=""):
    settings = release.settings
    configuration = settings["gcloud.configurations"][name]

    directory = worktree / settings["asah.composer_directory"]
    script = directory / settings["asah.composer_script"]

    if not script.exists():
        raise RuntimeError(
            f"{run['ref']} has no {settings['asah.composer_directory']}/"
            f"{settings['asah.composer_script']}")

    environment = {
        **os.environ,

        # This upload's own configuration, so uploads running at the same
        # time never depend on the machine's active one.

        "CLOUDSDK_ACTIVE_CONFIG_NAME": name,
        "CLOUDSDK_CORE_DISABLE_PROMPTS": "1",
        "LCP_PROJECT_ID": configuration.get("lcp_project_id", name),
        "PROJECT_ID": configuration["project"],
        "REGION": configuration["region"],
    }

    for attempt in (1, 2):
        if wait_for_login(run, stage_name) == "ABORTED":
            return "ABORTED"

        release.append_log(
            run, stage_name,
            f"{prefix}$ LCP_PROJECT_ID={environment['LCP_PROJECT_ID']} "
            f"PROJECT_ID={environment['PROJECT_ID']} REGION={environment['REGION']} "
            f"{settings['asah.composer_script']}\n")

        code = stream(run, stage_name, ["bash", str(script)], directory, environment, prefix)

        if code == 0:
            return None

        if run["cancelRequested"]:
            return "ABORTED"

        # A login that expired during the upload: wait for a new login and
        # upload again; importing the same files twice is harmless.

        if attempt == 1 and gcloud.login_problem():
            release.append_log(
                run, stage_name,
                f"{prefix}[LDP Releaser] The gcloud login expired during the upload; it "
                "starts again once you log in\n")

            continue

        break

    raise RuntimeError(f"Uploading the DAGs to {name} failed (exit code {code})")


def validate(payload):
    settings = release.settings

    if not composer_enabled(settings):
        raise ValueError("The team settings have no Composer setup")

    problem = next(iter(problems(settings)), None)

    if problem:
        raise ValueError(problem)

    available = [
        environment for environment in settings.environments()
        if environment in settings["gcloud.environments"]
    ]

    environments = payload.get("environments") or []

    if not isinstance(environments, list) or not environments or not set(
            environments) <= set(available):

        raise ValueError(f"Pick environments among {', '.join(available)}")

    ref = str(payload.get("ref", "")).strip()

    if not re.fullmatch(r"[\w./-]+", ref):
        raise ValueError("Enter the Asah branch, tag or commit to take the DAGs from")

    for environment in environments:
        for name in settings["gcloud.environments"][environment]:
            if not settings["gcloud.configurations"][name].get("region"):
                raise ValueError(f"gcloud configuration {name} has no region in the team settings")

    return [environment for environment in available if environment in environments], ref


def activate_configuration(run, stage_name, name):

    # The active gcloud configuration follows the deploy, for gcloud commands
    # run by hand meanwhile. The steps set their project themselves, so a
    # failure is only logged.

    problem = gcloud.activate(name)

    if problem:
        release.append_log(run, stage_name, f"Could not activate gcloud configuration {name}: {problem}\n")
    else:
        release.update_run(run, gcloudConfiguration=name)


def wait_for_login(run, stage_name):
    problem = gcloud.login_problem()

    if not problem:
        return None

    release.update_stage(
        run, stage_name, needsGcloudLogin=True,
        why=f"{problem[0].upper()}{problem[1:]}. Use the Log in to gcloud button.")

    while gcloud.login_problem():
        if release.sleep_unless_cancelled(run, LOGIN_POLL_SECONDS, halt=True):
            release.update_stage(run, stage_name, needsGcloudLogin=False)

            return "ABORTED"

    release.update_stage(run, stage_name, needsGcloudLogin=False, why=None)
    release.append_log(run, stage_name, "gcloud login is valid again\n")

    return None
