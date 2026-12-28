import argparse
import collections
import difflib
import hashlib
import io
import json
import os
from pathlib import Path
import random
import re
import signal
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
import zipfile


SOURCE_SHA = "5251a1962fb8d77352e13123610a772111b4d132"
PROFILER_SHA = "b76be98d4b8a589e561d4a9b60f2314026d23c28"
PROFILER_VERSION = "1.0.0-alpha-1"
VARIANTS = {
    "baseline": ({}, []),
    "c1-maven": ({"MAVEN_OPTS": "-XX:TieredStopAtLevel=1"}, []),
    "c1-children": (
        {
            "JAVA_TOOL_OPTIONS": "-XX:TieredStopAtLevel=1",
            "MAVEN_OPTS": "-XX:TieredStopAtLevel=4",
        },
        [],
    ),
    "c1-all": ({"JAVA_TOOL_OPTIONS": "-XX:TieredStopAtLevel=1"}, []),
    "reactor-1c": ({}, ["-T1C"]),
    "forks-2": ({}, ["-DforkCount=2"]),
    "parallel-gc": ({"JAVA_TOOL_OPTIONS": "-XX:+UseParallelGC"}, []),
}
SCREEN_VARIANTS = [name for name in VARIANTS if name != "baseline"]


def parallel_test_arguments(threads, methods=False):
    prefix = "-Djunit.jupiter.execution.parallel."
    return [
        prefix + "enabled=true",
        prefix + f"mode.default={'concurrent' if methods else 'same_thread'}",
        prefix + f"mode.classes.default={'same_thread' if methods else 'concurrent'}",
        prefix + "config.strategy=fixed",
        prefix + f"config.fixed.parallelism={threads}",
        prefix + f"config.fixed.max-pool-size={threads}",
        prefix + "config.fixed.saturate=true",
    ]


VARIANTS.update({
    "reactor-2": ({}, ["-T2"]),
    "forks-2-isolated": ({}, ["-Pbenchmark-fork-isolation", "-DforkCount=2"]),
    "junit-classes-2": ({}, parallel_test_arguments(2)),
    "junit-classes-4": ({}, parallel_test_arguments(4)),
    "junit-methods-2": ({}, parallel_test_arguments(2, methods=True)),
    "serial-gc-children": (
        {
            "JAVA_TOOL_OPTIONS": "-XX:+UseSerialGC",
            "MAVEN_OPTS": "-XX:-UseSerialGC -XX:+UseG1GC",
        },
        [],
    ),
    "heap-512m-2g": ({"JAVA_TOOL_OPTIONS": "-Xms512m -Xmx2g"}, []),
})
FOLLOWUP_TREATMENTS = [
    "junit-classes-2",
    "junit-classes-4",
    "junit-methods-2",
    "c1-children",
    "c1-children,forks-2",
    "c1-children,reactor-1c",
    "c1-children,reactor-1c,forks-2",
    "parallel-gc",
    "serial-gc-children",
    "heap-512m-2g",
]


def capture(command):
    result = subprocess.run(command, text=True, capture_output=True)
    return (result.stdout + result.stderr).strip()


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def java_processes():
    processes = {}
    for line in capture(["jps", "-lv"]).splitlines():
        fields = line.split(" ", 1)
        if len(fields) == 2 and fields[0].isdigit() and "sun.tools.jps.Jps" not in fields[1]:
            processes[int(fields[0])] = fields[1]
    return processes


def tests(root, started):
    totals = collections.Counter()
    suites = []
    failed_cases = []
    for directory in ("surefire-reports", "failsafe-reports"):
        for report in sorted(root.glob(f"**/target/{directory}/TEST-*.xml")):
            if report.stat().st_mtime < started:
                continue
            suite = ET.parse(report).getroot()
            counts = {key: int(suite.get(key, "0")) for key in ("tests", "failures", "errors", "skipped")}
            totals.update(counts)
            suites.append({"path": str(report.relative_to(root)), **counts})
            for case in suite.findall(".//testcase"):
                for failure in list(case.findall("failure")) + list(case.findall("error")):
                    failed_cases.append({
                        "suite": str(report.relative_to(root)),
                        "class": case.get("classname"),
                        "test": case.get("name"),
                        "type": failure.get("type"),
                        "message": (failure.get("message") or "")[:4000],
                        "stackTrace": (failure.text or "")[:16000],
                    })
    identities = "\n".join(f"{row['path']}:{row['tests']}" for row in suites)
    return {
        **dict(totals),
        "suites": len(suites),
        "suiteCountSha256": hashlib.sha256(identities.encode()).hexdigest(),
        "bySuite": suites,
        "failedCases": failed_cases,
    }


def combine(names):
    environment = {}
    arguments = []
    for name in names.split(","):
        env, args = VARIANTS[name]
        for key, value in env.items():
            environment[key] = (environment.get(key, "") + " " + value).strip()
        arguments.extend(args)
    return environment, arguments


def measure(root, output, label, names, repository, settings, offline=True, profiled=True):
    destination = output / label
    destination.mkdir()
    environment = os.environ.copy()
    for key in ("MAVEN_OPTS", "JAVA_TOOL_OPTIONS", "JDK_JAVA_OPTIONS", "MAVEN_ARGS"):
        environment.pop(key, None)
    overrides, extra = combine(names)
    environment.update(overrides)
    command = [
        str(root / "mvnw"), "-B", "-ntp", "-V", "-Dstyle.color=never",
        f"-Dmaven.repo.local={repository}",
        f"-Dmvnlens.outputDirectory={destination / 'mvnlens'}",
        f"-Dmvnlens.jfr.settings={settings}",
    ]
    if offline:
        command.append("--offline")
    if not profiled:
        command.append("-Dmvnlens.disabled=true")
    command.extend(extra + ["clean", "verify"])
    before = java_processes()
    started = time.time()
    monotonic = time.perf_counter()
    timed_out = False
    with (destination / "maven.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(
            command, cwd=root, env=environment, stdout=log,
            stderr=subprocess.STDOUT, start_new_session=True,
        )
        try:
            process.wait(timeout=600)
        except subprocess.TimeoutExpired:
            timed_out = True
            os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                os.killpg(process.pid, signal.SIGKILL)
                process.wait()
    external_seconds = time.perf_counter() - monotonic
    exit_code = 124 if timed_out else process.returncode
    after = java_processes()
    test_results = tests(root, started)
    write_json(destination / "tests.json", test_results)
    measurement = {
        "label": label,
        "variant": names,
        "profiled": profiled,
        "offline": offline,
        "command": command,
        "environmentOverrides": overrides,
        "startEpochSeconds": started,
        "externalWallSeconds": external_seconds,
        "exitCode": exit_code,
        "timedOut": timed_out,
        "tests": {
            key: value for key, value in test_results.items()
            if key not in ("bySuite", "failedCases")
        },
        "javaProcessesBefore": before,
        "javaProcessesAfter": after,
        "stoppedKotlinDaemonPids": [],
    }
    log_text = (destination / "maven.log").read_text(encoding="utf-8", errors="replace")
    times = re.findall(r"Total time:\s+([0-9.]+)\s+s", log_text)
    if times:
        measurement["loggedMavenSeconds"] = float(times[-1])
    model_path = destination / "mvnlens" / "model.json"
    if model_path.exists():
        model = json.loads(model_path.read_text(encoding="utf-8"))
        measurement["session"] = model.get("session", {})
        measurement["modelEnvironment"] = model.get("environment", {})
        compilation = collections.defaultdict(lambda: {"count": 0, "durationMs": 0})
        for event in model.get("jit", []):
            compiler = "C2" if event.get("level", 0) >= 4 else "C1"
            key = f"{event.get('jvm', 'unknown')}|{compiler}"
            compilation[key]["count"] += 1
            compilation[key]["durationMs"] += event.get("durationMs", 0)
        measurement["dashboardCompilation"] = dict(compilation)
    for pid, command_line in after.items():
        if pid not in before and "org.jetbrains.kotlin.daemon.KotlinCompileDaemon" in command_line:
            os.kill(pid, signal.SIGTERM)
            measurement["stoppedKotlinDaemonPids"].append(pid)
    write_json(destination / "measurement.json", measurement)
    print(
        f"{label}: exit={exit_code}, wall={external_seconds:.3f}s, "
        f"tests={test_results.get('tests', 0)}, failures={test_results.get('failures', 0)}, "
        f"errors={test_results.get('errors', 0)}",
        flush=True,
    )
    recordings = sorted((destination / "mvnlens").glob("jfr/**/*.jfr"))
    if recordings:
        extractor = Path(__file__).with_name("SummarizeJfr.java")
        result = subprocess.run(
            ["java", str(extractor), *map(str, recordings)],
            capture_output=True, text=True, check=True,
        )
        (destination / "jfr-summary.json").write_text(result.stdout, encoding="utf-8")
    if exit_code:
        print("\n".join(log_text.splitlines()[-90:]), flush=True)
    if profiled and exit_code == 0 and not model_path.exists():
        raise RuntimeError(f"No mvn-lens model for successful build {label}")
    return measurement


def add_reactor_dependency(root, output):
    relative = "assertj-tests/assertj-integration-tests/assertj-core-spring-boot/pom.xml"
    pom = root / relative
    before = pom.read_text(encoding="utf-8")
    dependency = (
        "  <dependencies>\n"
        "    <dependency>\n"
        "      <groupId>org.assertj</groupId>\n"
        "      <artifactId>assertj-core</artifactId>\n"
        "      <scope>test</scope>\n"
        "    </dependency>"
    )
    after, count = re.subn(r"(?m)^  <dependencies>$", dependency, before, count=1)
    if count != 1:
        raise RuntimeError("Could not locate the Spring Boot module's direct dependencies")
    ET.fromstring(after)
    pom.write_text(after, encoding="utf-8")
    patch = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile=f"a/{relative}", tofile=f"b/{relative}",
    ))
    (output / "spring-boot-reactor-edge.patch").write_text(patch, encoding="utf-8")
    return {
        "path": relative,
        "originalSha256": hashlib.sha256(before.encode()).hexdigest(),
        "patchedSha256": hashlib.sha256(after.encode()).hexdigest(),
        "reason": "Declare the existing transitive AssertJ test dependency as a reactor ordering edge.",
        "appliedTo": "Every sample in this suite, including its baselines.",
    }


def add_fork_isolation(root, output):
    pom = root / "pom.xml"
    before = pom.read_text(encoding="utf-8")
    profile = """    <profile>
      <id>benchmark-fork-isolation</id>
      <build>
        <plugins>
          <plugin>
            <groupId>org.apache.maven.plugins</groupId>
            <artifactId>maven-surefire-plugin</artifactId>
            <configuration>
              <workingDirectory>${project.build.directory}/test-fork-${surefire.forkNumber}</workingDirectory>
            </configuration>
          </plugin>
          <plugin>
            <groupId>org.apache.maven.plugins</groupId>
            <artifactId>maven-failsafe-plugin</artifactId>
            <configuration>
              <workingDirectory>${project.build.directory}/test-fork-${surefire.forkNumber}</workingDirectory>
            </configuration>
          </plugin>
        </plugins>
      </build>
    </profile>
"""
    after, count = re.subn(r"(?m)^  </profiles>$", profile + "  </profiles>", before, count=1)
    if count != 1:
        raise RuntimeError("Could not locate the root POM profiles")
    ET.fromstring(after)
    pom.write_text(after, encoding="utf-8")
    patch = "".join(difflib.unified_diff(
        before.splitlines(keepends=True), after.splitlines(keepends=True),
        fromfile="a/pom.xml", tofile="b/pom.xml",
    ))
    (output / "fork-working-directory.patch").write_text(patch, encoding="utf-8")
    return {
        "path": "pom.xml",
        "originalSha256": hashlib.sha256(before.encode()).hexdigest(),
        "patchedSha256": hashlib.sha256(after.encode()).hexdigest(),
        "reason": "Separate each fork's working directory so relative filesystem fixtures do not collide.",
        "appliedTo": "Profile declared for every sample; active only for forks-2-isolated treatments.",
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--block", type=int, required=True)
    parser.add_argument(
        "--suite", choices=["screen", "confirm", "parallel", "test-screen", "followup"], default="screen"
    )
    parser.add_argument("--candidate", default="c1-children")
    parser.add_argument("--treatments", default="")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = Path.cwd()
    output = args.output.resolve()
    output.mkdir(parents=True)
    source_patches = (
        [add_reactor_dependency(root, output)]
        if args.suite in ("parallel", "test-screen", "followup") else []
    )
    treatments = [value.strip() for value in args.treatments.split(";") if value.strip()]
    if args.suite == "followup" and (not treatments or len(treatments) != len(set(treatments))):
        raise ValueError("Follow-up requires distinct semicolon-separated treatments")
    for treatment in treatments:
        if "baseline" in treatment.split(","):
            raise ValueError("Baselines are supplied by the harness, not as treatments")
        combine(treatment)
    if any("forks-2-isolated" in treatment.split(",") for treatment in treatments + [args.candidate]):
        source_patches.append(add_fork_isolation(root, output))
    repository = Path(os.environ["RUNNER_TEMP"]) / "assertj-benchmark-m2"
    if repository.exists():
        raise RuntimeError("The benchmark requires a fresh, isolated dependency repository")
    repository.mkdir()
    extension = root / ".mvn" / "extensions.xml"
    extension.write_text(
        extension.read_text(encoding="utf-8").replace("0.1.0-SNAPSHOT", PROFILER_VERSION),
        encoding="utf-8",
    )
    url = (
        "https://repo.maven.apache.org/maven2/io/github/mvn-perf/mvn-lens-jfr-control/"
        f"{PROFILER_VERSION}/mvn-lens-jfr-control-{PROFILER_VERSION}.jar"
    )
    settings_artifact = urllib.request.urlopen(url, timeout=60).read()
    with zipfile.ZipFile(io.BytesIO(settings_artifact)) as artifact:
        source_settings = artifact.read("mvnlens.jfc")
    configuration = ET.fromstring(source_settings)
    for setting in configuration.findall("./event[@name='jdk.Compilation']/setting[@name='threshold']"):
        setting.text = "0 ms"
    settings = output / "all-compilations.jfc"
    ET.ElementTree(configuration).write(settings, encoding="utf-8", xml_declaration=True)
    environment = {
        "sourceSha": capture(["git", "rev-parse", "HEAD"]),
        "expectedSourceSha": SOURCE_SHA,
        "harnessSha": os.environ.get("GITHUB_SHA"),
        "profilerVersion": PROFILER_VERSION,
        "profilerSha": PROFILER_SHA,
        "profilerSettingsArtifact": url,
        "profilerSettingsArtifactSha256": hashlib.sha256(settings_artifact).hexdigest(),
        "sourcePatches": source_patches,
        "stockJfcSha256": hashlib.sha256(source_settings).hexdigest(),
        "experimentJfcSha256": hashlib.sha256(settings.read_bytes()).hexdigest(),
        "block": args.block,
        "suite": args.suite,
        "java": capture(["java", "-version"]),
        "cpu": json.loads(capture(["lscpu", "--json"])),
        "memory": capture(["free", "-b"]),
        "os": capture(["uname", "-a"]),
        "runnerImage": os.environ.get("ImageOS"),
        "runnerImageVersion": os.environ.get("ImageVersion"),
        "runId": os.environ.get("GITHUB_RUN_ID"),
        "runAttempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
    }
    if environment["sourceSha"] != SOURCE_SHA:
        raise RuntimeError("Unexpected AssertJ source revision")
    write_json(output / "environment.json", environment)
    results = []
    cold = measure(root, output, "cold", "baseline", repository, settings, offline=False)
    results.append(cold)
    if cold["exitCode"]:
        raise RuntimeError("The cold baseline must pass before comparing optimizations")
    if args.suite in ("screen", "test-screen"):
        order = list(SCREEN_VARIANTS if args.suite == "screen" else FOLLOWUP_TREATMENTS)
        random.Random((20261227 if args.suite == "screen" else 20261228) + args.block).shuffle(order)
        order = ["baseline-start", *order, "baseline-end"]
        write_json(output / "order.json", order)
        for name in order:
            variant = "baseline" if name.startswith("baseline-") else name
            label = name.replace(",", "__")
            results.append(measure(root, output, label, variant, repository, settings))
    else:
        if args.suite == "parallel":
            order = [
                ("baseline", "baseline"),
                ("reactor", "reactor-1c"),
                ("combined", "c1-children,reactor-1c"),
            ]
        elif args.suite == "followup":
            order = [("baseline", "baseline")] + [
                (treatment.replace(",", "__"), treatment) for treatment in treatments
            ]
            offset = (args.block - 1) % len(order)
            order = order[offset:] + order[:offset]
        else:
            order = [("baseline", "baseline"), ("candidate", args.candidate)]
        if args.block % 2 == 0:
            order.reverse()
        write_json(output / "order.json", order)
        for label, variant in order:
            results.append(measure(root, output, f"profiled-{label}", variant, repository, settings))
        for label, variant in reversed(order):
            results.append(
                measure(root, output, f"unprofiled-{label}", variant, repository, settings, profiled=False)
            )
    baseline_tests = cold["tests"]
    for result in results:
        result["testCountsMatchBaseline"] = result["tests"] == baseline_tests
        result["timingEligible"] = result["exitCode"] == 0 and result["testCountsMatchBaseline"]
        write_json(output / result["label"] / "measurement.json", result)
    write_json(output / "measurements.json", results)
    if any(row["exitCode"] for row in results):
        raise RuntimeError("At least one variant failed; its timing is not a valid optimization result")
    for result in results:
        if not result["testCountsMatchBaseline"]:
            raise RuntimeError(f"Test coverage/counts changed in {result['label']}")


if __name__ == "__main__":
    main()
