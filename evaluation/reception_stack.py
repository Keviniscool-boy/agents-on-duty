"""Create/remove only labelled acceptance resources. Never reads .env."""
import argparse
import json
from pathlib import Path
import subprocess
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]
NETWORK = "aod-reception-check"
LABEL = "aod.acceptance=reception"
CONTAINERS = ["aod-reception-web", "aod-reception-live", "aod-reception-redis", "aod-reception-mysql"]
VOLUMES = ["aod-reception-data", "aod-reception-vectors"]


def docker(*args, capture=False):
    result = subprocess.run(["docker", *args], cwd=ROOT, check=True, text=True, capture_output=capture)
    return result.stdout if capture else None


def inspect(kind, name):
    field = "{{json .Config.Labels}}" if kind == "container" else "{{json .Labels}}"
    result = subprocess.run(["docker", kind, "inspect", "--format", field, name], cwd=ROOT, capture_output=True, text=True)
    if result.returncode:
        return None
    return {"labels": json.loads(result.stdout) or {}}


def stop():
    # Validate every concrete removal target before changing anything.
    targets = []
    for kind, names in [("container", CONTAINERS), ("volume", VOLUMES), ("network", [NETWORK])]:
        for name in names:
            info = inspect(kind, name)
            if info is None:
                continue
            labels = info["labels"]
            if (labels or {}).get("aod.acceptance") != "reception":
                raise SystemExit(f"Refusing to remove unlabelled resource: {name}")
            targets.append((kind, name))
    for kind, name in targets:
        docker(kind, "rm", *(["-f"] if kind == "container" else []), name)


def start():
    for kind, names in [("container", CONTAINERS), ("volume", VOLUMES), ("network", [NETWORK])]:
        for name in names:
            if inspect(kind, name):
                raise SystemExit(f"Acceptance resource already exists: {name}; use stop for owned test resources first")
    docker("build", "-t", "aod-reception-app:check", ".")
    docker("build", "--build-arg", "VITE_API_URL=http://localhost:19080", "-t", "aod-reception-web:check", "./frontend")
    docker("network", "create", "--label", LABEL, NETWORK)
    for volume in VOLUMES:
        docker("volume", "create", "--label", LABEL, volume)
    def run(name, *options):
        docker("run", "-d", "--name", name, "--network", NETWORK, "--label", LABEL, *options)
    run("aod-reception-mysql", "-e", "MYSQL_ROOT_PASSWORD=reception_test_password", "-e", "MYSQL_DATABASE=smart_cs", "mysql:8.0")
    run("aod-reception-redis", "redis:7-alpine")
    for attempt in range(40):
        ready = subprocess.run(["docker", "exec", "aod-reception-mysql", "mysql", "-uroot", "-preception_test_password", "-e", "SELECT 1"], capture_output=True)
        if ready.returncode == 0:
            break
        if attempt == 39:
            raise SystemExit("Isolated MySQL did not become ready")
        time.sleep(1)
    command = ["-p", "127.0.0.1:19000:8000", "-v", "aod-reception-data:/app/data", "-v", "aod-reception-vectors:/app/vector_store"]
    for key, value in {
        "MYSQL_HOST": "aod-reception-mysql", "MYSQL_PORT": "3306", "MYSQL_USER": "root",
        "MYSQL_PASSWORD": "reception_test_password", "MYSQL_DATABASE": "smart_cs",
        "REDIS_URL": "redis://aod-reception-redis:6379/0", "OPENAI_API_KEY": "dummy-reception-key",
        "OPENAI_BASE_URL": "http://127.0.0.1:9/v1", "MODEL_NAME": "controlled-unavailable",
        "JWT_SECRET_KEY": "reception-test-secret-at-least-32-bytes", "COOKIE_SECURE": "false",
        "CORS_ALLOW_ORIGINS": "http://localhost:19080",
    }.items():
        command.extend(["-e", f"{key}={value}"])
    run("aod-reception-live", *command, "aod-reception-app:check")
    for attempt in range(40):
        try:
            with urlopen("http://localhost:19000/health", timeout=2) as response:
                if response.status == 200:
                    break
        except OSError:
            pass
        if attempt == 39:
            raise SystemExit("Isolated application did not become ready")
        time.sleep(1)
    seed = """from auth.database import create_user,set_user_role
for name,role in [('reception_customer','user'),('reception_staff','agent'),('reception_staff_b','agent')]:
    create_user(name,'Only-reception-test-123!')
    if role!='user': set_user_role(name,role)
print('Created isolated reception accounts')
"""
    subprocess.run(["docker", "exec", "-i", "aod-reception-live", "python", "-"], input=seed, text=True, check=True)
    config = ROOT / "evaluation" / "reception.nginx.conf"
    run("aod-reception-web", "-p", "127.0.0.1:19080:80", "--mount",
        f"type=bind,source={config},target=/etc/nginx/conf.d/default.conf,readonly", "aod-reception-web:check")
    print("Isolated reception stack ready at localhost:19080", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["start", "stop"])
    args = parser.parse_args()
    start() if args.action == "start" else stop()
