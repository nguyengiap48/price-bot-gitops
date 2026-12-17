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


def env_names(container: dict) -> set[str]:
    return {e["name"] for e in container.get("env") or []}


def check_phase2(on: dict, expect) -> None:
    flags = ("scheduler.enabled=true", "productWorker.enabled=true")
    plain = render(*flags, "productWorker.keda.enabled=false")
    keda = render(*flags, "productWorker.keda.enabled=true")

    cj = plain.get(("CronJob", "price-bot-scheduler"))
    expect(cj is not None, "thiếu CronJob price-bot-scheduler")
    if cj:
        expect(annotations(cj).get(WAVE) == "1", "scheduler phải có sync-wave 1")
        expect(cj["spec"].get("concurrencyPolicy") == "Forbid", "scheduler phải concurrencyPolicy Forbid")
        c = cj["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        expect(c["command"] == ["python", "-m", "app.scheduler"], f"lệnh scheduler sai: {c['command']}")
        expect("REDIS_QUEUE_URL" in env_names(c), "scheduler thiếu env REDIS_QUEUE_URL")

    dep = plain.get(("Deployment", "price-bot-product-worker"))
    expect(dep is not None, "thiếu Deployment price-bot-product-worker")
    if dep:
        expect(annotations(dep).get(WAVE) == "1", "product worker phải có sync-wave 1")
        expect(dep["spec"].get("replicas") == 1, "product worker không KEDA phải replicas 1")
        c = dep["spec"]["template"]["spec"]["containers"][0]
        expect(c["command"] == ["python", "-m", "app.product_worker"], f"lệnh worker sai: {c['command']}")
        expect({"REDIS_QUEUE_URL", "SHOP_MIN_INTERVAL_SECONDS", "SHOP_USER_AGENT", "TGDD_PROVINCE_ID"}
               <= env_names(c), f"worker thiếu env hàng đợi/sàn: {env_names(c)}")
    expect(("ScaledObject", "price-bot-product-worker") not in plain, "ScaledObject chỉ có khi keda.enabled")
    svc = plain.get(("Service", "price-bot-product-worker"))
    expect(svc is not None and svc["spec"]["ports"][0]["name"] == "http-metrics",
           "Service product worker phải có cổng http-metrics")

    kdep = keda.get(("Deployment", "price-bot-product-worker"))
    expect(kdep is not None and "replicas" not in kdep["spec"],
           "khi KEDA bật, Deployment không được đặt replicas (để KEDA quản)")
    so = keda.get(("ScaledObject", "price-bot-product-worker"))
    expect(so is not None, "thiếu ScaledObject khi keda.enabled")
    if so:
        spec = so["spec"]
        expect((spec.get("minReplicaCount"), spec.get("maxReplicaCount")) == (0, 3), "ScaledObject min/max phải 0/3")
        expect(spec["scaleTargetRef"]["name"] == "price-bot-product-worker", "ScaledObject trỏ sai Deployment")
        trig = spec["triggers"][0]
        md = trig["metadata"]
        expect(trig["type"] == "redis-streams", "trigger phải là redis-streams")
        expect(md.get("stream") == "crawl:products" and md.get("consumerGroup") == "product-workers",
               f"trigger stream/group sai: {md}")
        expect(md.get("lagCount") == "5" and md.get("activationLagCount") == "0", f"lagCount sai: {md}")
        expect(md.get("address", "").startswith("redis-queue."), f"địa chỉ redis-queue sai: {md.get('address')}")
        expect(annotations(so).get(WAVE) == "2", "ScaledObject phải có sync-wave 2")

    api = on.get(("Deployment", "price-bot-api"))
    if api:
        expect("REDIS_QUEUE_URL" in env_names(api["spec"]["template"]["spec"]["containers"][0]),
               "api thiếu env REDIS_QUEUE_URL")

    sm = on.get(("ServiceMonitor", "price-bot-metrics"))
    expect(sm is not None and "price-bot-product-worker" in sm["spec"]["selector"]["matchExpressions"][0]["values"],
           "ServiceMonitor phải chọn price-bot-product-worker")
    rule = on.get(("PrometheusRule", "price-bot-alerts"))
    alerts = {r["alert"]: r for g in (rule or {"spec": {"groups": []}})["spec"]["groups"] for r in g["rules"]}
    for name in ["ProductShopFailing", "CrawlQueueLagGrowing", "ProductSchedulerStopped"]:
        expect(name in alerts, f"thiếu alert {name}")
    if "ProductShopFailing" in alerts:
        expect("{{ $labels.shop }}" in alerts["ProductShopFailing"]["annotations"]["summary"],
               "ProductShopFailing phải in tên sàn (render ra {{ $labels.shop }})")
        # Counter của pod worker (KEDA về 0) sống quá ngắn để rate() thấy; dùng gauge scheduler tính từ Postgres
        expr = alerts["ProductShopFailing"]["expr"]
        expect("product_shop_failed" in expr and "product_crawl_total" not in expr,
               f"ProductShopFailing phải dựa trên product_shop_failed/product_shop_checked: {expr}")


def check_phase3(expect) -> None:
    base = ("api.enabled=true", "productWorker.enabled=true", "productWorker.keda.enabled=false")
    off = render(*base, "notifier.enabled=false")
    for key in [("Deployment", "price-bot-notifier"), ("Service", "price-bot-notifier")]:
        expect(key not in off, f"{key} phải tắt khi notifier.enabled=false")

    on = render(*base, "notifier.enabled=true", "auth.devLogin=true", "auth.botUsername=pricebot_test_bot",
                "publicBaseUrl=http://pricebot.local:30080")
    dep = on.get(("Deployment", "price-bot-notifier"))
    expect(dep is not None, "thiếu Deployment price-bot-notifier")
    if dep:
        expect(annotations(dep).get(WAVE) == "1", "notifier phải có sync-wave 1")
        expect(dep["spec"].get("replicas") == 1, "notifier phải đúng 1 replica")
        expect((dep["spec"].get("strategy") or {}).get("type") == "Recreate",
               "notifier phải strategy Recreate (không có 2 notifier cùng gửi lúc rollout)")
        c = dep["spec"]["template"]["spec"]["containers"][0]
        expect(c["command"] == ["python", "-m", "app.notifier"], f"lệnh notifier sai: {c['command']}")
        expect("REDIS_QUEUE_URL" in env_names(c), "notifier thiếu env REDIS_QUEUE_URL")
        expect(c["ports"][0]["name"] == "http-metrics", "notifier phải mở cổng http-metrics")
    svc = on.get(("Service", "price-bot-notifier"))
    expect(svc is not None and svc["spec"]["ports"][0]["name"] == "http-metrics",
           "Service notifier phải có cổng http-metrics")

    api = on.get(("Deployment", "price-bot-api"))
    if api:
        env = {e["name"]: e.get("value") for e in api["spec"]["template"]["spec"]["containers"][0]["env"]}
        expect(env.get("AUTH_DEV_LOGIN") == "true", f"api AUTH_DEV_LOGIN sai: {env.get('AUTH_DEV_LOGIN')}")
        expect(env.get("TELEGRAM_BOT_USERNAME") == "pricebot_test_bot", "api thiếu TELEGRAM_BOT_USERNAME")
        expect(env.get("COOKIE_SECURE") == "false", f"api COOKIE_SECURE sai: {env.get('COOKIE_SECURE')}")
    else:
        expect(False, "thiếu Deployment price-bot-api")
    worker = on.get(("Deployment", "price-bot-product-worker"))
    if worker:
        env = {e["name"]: e.get("value") for e in worker["spec"]["template"]["spec"]["containers"][0]["env"]}
        expect(env.get("PUBLIC_BASE_URL") == "http://pricebot.local:30080", "worker thiếu PUBLIC_BASE_URL")

    default = render("api.enabled=true")
    api_default = default.get(("Deployment", "price-bot-api"))
    if api_default:
        env = {e["name"]: e.get("value") for e in api_default["spec"]["template"]["spec"]["containers"][0]["env"]}
        expect(env.get("AUTH_DEV_LOGIN") in ("true", "false"), "AUTH_DEV_LOGIN phải là chuỗi true/false")

    sm = on.get(("ServiceMonitor", "price-bot-metrics"))
    expect(sm is not None and "price-bot-notifier" in sm["spec"]["selector"]["matchExpressions"][0]["values"],
           "ServiceMonitor phải chọn price-bot-notifier")
    rule = on.get(("PrometheusRule", "price-bot-alerts"))
    alerts = {r["alert"]: r for g in (rule or {"spec": {"groups": []}})["spec"]["groups"] for r in g["rules"]}
    expect("NotifierFailing" in alerts, "thiếu alert NotifierFailing")
    if "NotifierFailing" in alerts:
        expr = alerts["NotifierFailing"]["expr"]
        expect("notifications_sent_total" in expr and "unless" in expr, f"NotifierFailing expr sai: {expr}")


DASHBOARD_METRICS = {
    "product_crawl_total", "product_crawl_duration_seconds_bucket", "product_shop_failed", "product_shop_checked",
    "crawl_queue_lag", "kube_deployment_status_replicas", "product_scheduler_last_run_timestamp_seconds",
    "product_scheduler_enqueued", "notifications_sent_total", "http_requests_total",
    "http_request_duration_highr_seconds_bucket", "pricebot_commands_total",
    "shopee_agent_last_seen_timestamp_seconds", "shopee_agent_status", "shopee_agent_pages_today",
    "shopee_watch_interval_seconds",
}
PROMQL_WORDS = {"sum", "by", "rate", "increase", "histogram_quantile", "clamp_min", "time", "le", "shop", "result",
                "status", "command", "namespace", "deployment", "price", "bot", "product", "worker", "handler",
                "metrics", "healthz", "readyz"}


def check_phase4_dashboard(expect) -> None:
    import json
    import re

    off = render("grafanaDashboard.enabled=false")
    expect(("ConfigMap", "price-bot-grafana-dashboard") not in off, "dashboard phải tắt khi grafanaDashboard.enabled=false")
    on = render("grafanaDashboard.enabled=true")
    cm = on.get(("ConfigMap", "price-bot-grafana-dashboard"))
    expect(cm is not None, "thiếu ConfigMap price-bot-grafana-dashboard")
    if not cm:
        return
    expect(cm["metadata"].get("namespace") == "monitoring", "ConfigMap dashboard phải ở namespace monitoring")
    expect(cm["metadata"].get("labels", {}).get("grafana_dashboard") == "1", "thiếu nhãn grafana_dashboard: \"1\"")
    try:
        dash = json.loads(cm["data"]["product-tracker.json"])
    except (KeyError, ValueError) as exc:
        expect(False, f"JSON dashboard lỗi: {exc}")
        return
    expect(dash.get("uid") == "price-bot-product-tracker", f"uid dashboard sai: {dash.get('uid')}")
    panels = dash.get("panels", [])
    expect(len(panels) >= 10, f"dashboard cần >= 10 panel, có {len(panels)}")
    for panel in panels:
        ds = (panel.get("datasource") or {}).get("uid")
        expect(ds == "${datasource}", f"panel {panel.get('title')!r} phải dùng datasource ${{datasource}}, đang là {ds!r}")
        for target in panel.get("targets", []):
            expr = re.sub(r'"[^"]*"', "", target.get("expr", ""))
            names = {w for w in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", expr) if not w.isdigit()}
            unknown = names - DASHBOARD_METRICS - PROMQL_WORDS - {"m", "h", "d", "s"}
            expect(not unknown, f"panel {panel.get('title')!r}: metric lạ {sorted(unknown)} trong {target.get('expr')}")
    names_used = {n for p in panels for t in p.get("targets", []) for n in DASHBOARD_METRICS if n in t.get("expr", "")}
    expect(names_used == DASHBOARD_METRICS, f"dashboard thiếu metric: {sorted(DASHBOARD_METRICS - names_used)}")
    # Final review M-2: p95 phải dùng histogram highr (bucket mặc định chỉ 0.1/0.5/1s); bỏ probe/scrape khỏi API
    api_exprs = [t["expr"] for p in panels for t in p.get("targets", []) if "http_request" in t.get("expr", "")]
    expect(all('handler!~"/metrics|/healthz|/readyz"' in e for e in api_exprs),
           f"panel API phải loại /metrics, /healthz, /readyz: {api_exprs}")


def check_phase4_runtime(expect) -> None:
    def container(doc: dict) -> dict:
        return doc["spec"]["template"]["spec"]["containers"][0]

    off = render("api.enabled=true", "api.hpa.enabled=false")
    expect(("HorizontalPodAutoscaler", "price-bot-api") not in off, "HPA phải tắt khi api.hpa.enabled=false")
    api_off = off.get(("Deployment", "price-bot-api"))
    expect(api_off is not None and "replicas" in api_off["spec"], "HPA tắt thì Deployment api phải có replicas")

    on = render("api.enabled=true", "api.hpa.enabled=true", "notifier.enabled=true",
                "publicBaseUrl=http://pricebot.local:30080")
    hpa = on.get(("HorizontalPodAutoscaler", "price-bot-api"))
    expect(hpa is not None, "thiếu HPA price-bot-api")
    if hpa:
        expect(hpa["apiVersion"] == "autoscaling/v2", f"HPA phải autoscaling/v2: {hpa['apiVersion']}")
        spec = hpa["spec"]
        expect(spec["scaleTargetRef"] == {"apiVersion": "apps/v1", "kind": "Deployment", "name": "price-bot-api"},
               f"HPA trỏ sai: {spec['scaleTargetRef']}")
        expect((spec["minReplicas"], spec["maxReplicas"]) == (1, 3), "HPA min/max phải 1/3")
        cpu = spec["metrics"][0]["resource"]
        expect(cpu["name"] == "cpu" and cpu["target"]["averageUtilization"] == 70, f"HPA CPU sai: {cpu}")
    api_on = on.get(("Deployment", "price-bot-api"))
    expect(api_on is not None and "replicas" not in api_on["spec"],
           "HPA bật thì Deployment api KHÔNG được có replicas (ArgoCD sẽ kéo số pod về)")

    bot = on.get(("Deployment", "price-bot"))
    expect(bot is not None, "thiếu Deployment price-bot (bot)")
    if bot:
        env = {e["name"]: e.get("value") for e in container(bot).get("env", [])}
        expect("REDIS_QUEUE_URL" in env, "bot thiếu env REDIS_QUEUE_URL (lệnh /watch đẩy job cào)")
        expect(env.get("PUBLIC_BASE_URL") == "http://pricebot.local:30080", "bot thiếu env PUBLIC_BASE_URL")

    notifier = on.get(("Deployment", "price-bot-notifier"))
    probe = (container(notifier).get("livenessProbe") or {}) if notifier else {}
    cmd = " ".join((probe.get("exec") or {}).get("command", []))
    expect("/tmp/notifier-alive" in cmd, f"notifier thiếu livenessProbe exec kiểm tra heartbeat: {probe}")


def check_phase5a(expect) -> None:
    import json

    on = render("api.enabled=true")
    api = on.get(("Deployment", "price-bot-api"))
    expect(api is not None, "thiếu Deployment price-bot-api")
    if api:
        env = {e["name"]: e for e in api["spec"]["template"]["spec"]["containers"][0].get("env", [])}
        for name, value in {"SHOPEE_DAILY_PAGE_BUDGET": "400", "SHOPEE_MIN_PAGE_GAP_SECONDS": "20",
                            "SHOPEE_WATCH_INTERVAL_SECONDS": "10800", "SHOPEE_WATCH_LIMIT": "5"}.items():
            expect(env.get(name, {}).get("value") == value, f"api thiếu env {name}={value}: {env.get(name)}")
        ref = ((env.get("AGENT_TOKEN") or {}).get("valueFrom") or {}).get("secretKeyRef") or {}
        expect(ref == {"name": "price-bot-agent", "key": "AGENT_TOKEN", "optional": True},
               f"AGENT_TOKEN phải lấy từ Secret price-bot-agent (optional): {ref}")
    for kind, name in on:
        if kind == "Deployment" and name != "price-bot-api":
            c = on[(kind, name)]["spec"]["template"]["spec"]["containers"][0]
            expect("AGENT_TOKEN" not in env_names(c), f"{name} không được nhận AGENT_TOKEN")
    values = (ROOT / "charts" / "price-bot" / "values.yaml").read_text(encoding="utf-8")
    import re
    expect(not re.search(r"(?im)^\s*(agent_?token|token)\s*:", values), "values.yaml không được chứa giá trị token")

    rules = on.get(("PrometheusRule", "price-bot-alerts"))
    alerts = {r.get("alert"): r for g in (rules or {}).get("spec", {}).get("groups", []) for r in g.get("rules", [])}
    offline, blocked = alerts.get("ShopeeAgentOffline"), alerts.get("ShopeeAgentBlocked")
    expect(offline is not None and "time() - shopee_agent_last_seen_timestamp_seconds > 1800" in offline["expr"]
           and offline.get("for") == "5m", f"thiếu/sai ShopeeAgentOffline: {offline}")
    expect(blocked is not None and 'shopee_agent_status{status=~"captcha|needs_login"} == 1' in blocked["expr"]
           and blocked.get("for") == "10m", f"thiếu/sai ShopeeAgentBlocked: {blocked}")

    cm = render("grafanaDashboard.enabled=true").get(("ConfigMap", "price-bot-grafana-dashboard"))
    panels = json.loads(cm["data"]["product-tracker.json"])["panels"] if cm else []
    expect(any(p.get("type") == "row" and p.get("title") == "Shopee agent" for p in panels), "dashboard thiếu hàng 'Shopee agent'")
    exprs = " ".join(t.get("expr", "") for p in panels for t in p.get("targets", []))
    for metric in ("shopee_agent_pages_today", "shopee_watch_interval_seconds", "shopee_agent_last_seen_timestamp_seconds"):
        expect(metric in exprs, f"dashboard thiếu panel dùng {metric}")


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

    # Cờ tắt thì không render (giá trị mặc định trong values.yaml có thể đã bật trên cụm).
    off = render("migrations.enabled=false", "api.enabled=false", "web.enabled=false", "ingress.enabled=false")
    expect(("Job", "price-bot-migrate") not in off, "migrate Job phải tắt khi migrations.enabled=false")
    for kind, name in [("Deployment", "price-bot-api"), ("Deployment", "price-bot-web"), ("Ingress", "price-bot")]:
        expect((kind, name) not in off, f"{kind}/{name} phải tắt khi cờ enabled=false")

    # Giai đoạn 2: cờ tắt thì không render (values.yaml trên cụm có thể đã bật).
    default = render("scheduler.enabled=false", "productWorker.enabled=false")
    for key in [("CronJob", "price-bot-scheduler"), ("Deployment", "price-bot-product-worker"),
                ("Service", "price-bot-product-worker"), ("ScaledObject", "price-bot-product-worker")]:
        expect(key not in default, f"{key} phải tắt khi cờ enabled=false")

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

    check_phase2(on, expect)
    check_phase3(expect)
    check_phase4_dashboard(expect)
    check_phase4_runtime(expect)
    check_phase5a(expect)

    for f in failures:
        print("FAIL:", f)
    print("OK" if not failures else f"{len(failures)} lỗi")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
