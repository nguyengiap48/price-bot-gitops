"""Kiểm tra chart price-bot sau khi render bằng helm template.

Chạy: python scripts/check_chart.py   (cần Docker để chạy image alpine/helm)
"""
import os
import subprocess
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
HELM_IMAGE = "alpine/helm:3.16.3"
WAVE = "argocd.argoproj.io/sync-wave"
HOOK = "argocd.argoproj.io/hook"


def helm(*args: str) -> str:
    env = {**os.environ, "MSYS_NO_PATHCONV": "1"}
    cmd = ["docker", "run", "--rm", "-v", f"{ROOT}:/w", "-w", "/w", HELM_IMAGE, *args]
    return subprocess.run(cmd, check=True, capture_output=True, text=True, encoding="utf-8", env=env).stdout


def render(*sets: str) -> dict[tuple[str, str], dict]:
    args = ["template", "t", "charts/price-bot"]
    for s in sets:
        args += ["--set", s]
    docs = [d for d in yaml.safe_load_all(helm(*args)) if d]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


def annotations(doc: dict) -> dict:
    return doc["metadata"].get("annotations") or {}


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    failures: list[str] = []

    def expect(cond: bool, msg: str) -> None:
        if not cond:
            failures.append(msg)

    # Trình format YAML (vd Prettier) hay biến {{ x }} thành { { x } }: YAML hiểu đó là object, không phải template.
    for tpl in sorted((ROOT / "charts").rglob("templates/*")):
        for no, line in enumerate(tpl.read_text(encoding="utf-8").splitlines(), 1):
            if "{ {" in line or "} }" in line:
                failures.append(f"{tpl.relative_to(ROOT)}:{no}: ngoặc template bị tách '{{ {{' / '}} }}'")

    try:
        helm("lint", "charts/price-bot")
    except subprocess.CalledProcessError as e:
        for f in failures:
            print("FAIL:", f)
        print("FAIL: helm lint lỗi:\n" + (e.stdout or "") + (e.stderr or ""))
        return 1

    # Mọi chỗ dùng secret của ứng dụng phải lấy từ .Values.secretName, không ghi cứng.
    custom = render("secretName=custom-secret")
    backup = custom[("CronJob", "postgres-backup-s3")]
    refs = [e["secretRef"]["name"] for e in
            backup["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["envFrom"]]
    expect(refs[0] == "custom-secret", f"backup-cronjob phải dùng .Values.secretName, đang là {refs[0]}")

    off = render()
    expect(("Job", "price-bot-migrate") not in off, "migrate Job phải tắt khi migrations.enabled=false")
    for kind, name in [("Deployment", "price-bot-api"), ("Deployment", "price-bot-web"), ("Ingress", "price-bot")]:
        expect((kind, name) not in off, f"{kind}/{name} phải tắt mặc định")

    on = render("migrations.enabled=true", "api.enabled=true", "web.enabled=true", "ingress.enabled=true")

    for key in [("Service", "postgres"), ("StatefulSet", "postgres"), ("Service", "redis"), ("Deployment", "redis"),
                ("Service", "redis-queue"), ("StatefulSet", "redis-queue")]:
        expect(key in on and annotations(on[key]).get(WAVE) == "-1", f"{key} phải có sync-wave -1")

    job = on.get(("Job", "price-bot-migrate"))
    expect(job is not None, "thiếu Job price-bot-migrate")
    if job:
        a = annotations(job)
        expect(a.get(HOOK) == "Sync" and a.get(WAVE) == "0", "Job migrate phải là hook Sync, wave 0")
        expect(job["spec"]["template"]["spec"]["containers"][0]["command"] == ["alembic", "upgrade", "head"],
               "Job migrate phải chạy alembic upgrade head")

    for key in [("Deployment", "price-bot"), ("CronJob", "price-bot-crawler"),
                ("Deployment", "price-bot-api"), ("Deployment", "price-bot-web")]:
        expect(key in on and annotations(on[key]).get(WAVE) == "1", f"{key} phải có sync-wave 1")

    rq = on.get(("StatefulSet", "redis-queue"))
    if rq:
        cmd = " ".join(rq["spec"]["template"]["spec"]["containers"][0]["command"])
        for flag in ["--appendonly yes", "--maxmemory 64mb", "--maxmemory-policy noeviction"]:
            expect(flag in cmd, f"redis-queue thiếu {flag}")

    ing = on.get(("Ingress", "price-bot"))
    expect(ing is not None, "thiếu Ingress price-bot")
    if ing:
        paths = {p["path"]: p["backend"]["service"]["name"] for p in ing["spec"]["rules"][0]["http"]["paths"]}
        expect(paths == {"/api": "price-bot-api", "/": "price-bot-web"}, f"Ingress paths sai: {paths}")

    def try_render(*sets: str) -> dict | None:
        try:
            return render(*sets)
        except subprocess.CalledProcessError as e:
            failures.append(f"render lỗi với {sets}: {e.stderr.strip().splitlines()[-1]}")
            return None

    # Ingress phải chịu được tls bị xóa/null và host wildcard (dấu * đầu dòng là alias trong YAML).
    base = "ingress.enabled=true"
    no_tls = try_render(base, "ingress.tls=null")
    if no_tls:
        expect("tls" not in no_tls[("Ingress", "price-bot")]["spec"], "Ingress không được có tls khi tls=null")
    wild = try_render(base, "ingress.host=*.pricebot.local", "ingress.tls.secretName=pricebot-tls")
    if wild:
        spec = wild[("Ingress", "price-bot")]["spec"]
        expect(spec["rules"][0]["host"] == "*.pricebot.local", "Ingress phải giữ nguyên host wildcard")
        expect(spec.get("tls") == [{"hosts": ["*.pricebot.local"], "secretName": "pricebot-tls"}],
               f"Ingress tls sai: {spec.get('tls')}")

    api_svc = on.get(("Service", "price-bot-api"))
    expect(api_svc is not None and api_svc["spec"]["ports"][0]["name"] == "http-metrics",
           "Service price-bot-api phải có cổng http-metrics")

    sm = on.get(("ServiceMonitor", "price-bot-metrics"))
    expect(sm is not None and "price-bot-api" in sm["spec"]["selector"]["matchExpressions"][0]["values"],
           "ServiceMonitor phải chọn price-bot-api")

    for f in failures:
        print("FAIL:", f)
    print("OK" if not failures else f"{len(failures)} lỗi")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
