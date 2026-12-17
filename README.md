# price-bot-gitops

Repository chứa **Helm Chart** quản lý toàn bộ tài nguyên Kubernetes của hệ thống `price-bot` dành cho **ArgoCD**.

## Thành phần trong Helm Chart (`charts/price-bot`)
- `templates/postgres.yaml`: PostgreSQL 16 StatefulSet kèm PersistentVolumeClaim (`2Gi` trên `local-path`).
- `templates/redis.yaml`: Redis 7 Deployment & Service dùng làm Cache và chống spam cảnh báo.
- `templates/bot-deployment.yaml`: Deployment chạy Telegram Bot (`Recreate` strategy tránh xung đột Long Polling).
- `templates/crawler-cronjob.yaml`: CronJob tự động chạy tiến trình cào dữ liệu mỗi 10 phút.
- `templates/redis-queue.yaml`: Redis riêng làm hàng đợi (StatefulSet + PVC, AOF, `noeviction`).
- `templates/migrate-job.yaml`: Job `alembic upgrade head` (hook Sync của ArgoCD) — bật bằng `migrations.enabled`.
- `templates/api.yaml`: FastAPI cho website (`python -m app.api`, cổng 8080) — bật bằng `api.enabled`.
- `templates/web.yaml`: giao diện React chạy trên nginx (image `price-bot-web`) — bật bằng `web.enabled`.
- `templates/ingress.yaml`: Ingress `/api` → api, `/` → web — bật bằng `ingress.enabled`, host ở `ingress.host`.
- `templates/scheduler-cronjob.yaml`: CronJob 5 phút/lần đẩy sản phẩm đến hạn vào hàng đợi `crawl:products` — bật bằng `scheduler.enabled`.
- `templates/product-worker.yaml`: Deployment worker cào giá sản phẩm (+ Service metrics, + ScaledObject KEDA khi `productWorker.keda.enabled`) — bật bằng `productWorker.enabled`.
- `templates/api-hpa.yaml`: HPA cho API theo CPU, bật bằng `api.hpa.enabled` (cần metrics-server).
- `templates/notifier.yaml`: Deployment gửi tin Telegram từ stream `notify:telegram` (1 replica, `Recreate`, giới hạn ~25 tin/giây, 1 tin/giây/chat) — bật bằng `notifier.enabled`.

## Thứ tự đồng bộ (ArgoCD sync-wave)
1. Wave `-1`: `postgres`, `redis`, `redis-queue`.
2. Wave `0`: Job `price-bot-migrate` (hook Sync) chạy Alembic.
3. Wave `1`: bot, crawler, api, web, scheduler, product worker, notifier.
4. Wave `2`: ScaledObject của product worker (sau khi Deployment đã tồn tại).

Không dùng PreSync cho migration vì trên cụm mới tinh (khôi phục DR / chuyển VPS) PreSync chạy trước khi Postgres tồn tại.

## Truy cập website trên cụm VM
Ingress-NGINX chạy ở chế độ NodePort:
```bash
kubectl get svc -n ingress-nginx ingress-nginx-controller   # xem NodePort của cổng 80
```
Thêm dòng `<IP-node> pricebot.local` vào file hosts của máy truy cập, rồi mở `http://pricebot.local:<NodePort>/` (giá vàng & Bitcoin ở `/market`).

## Cài KEDA (một lần cho cả cụm)
KEDA scale product worker theo số job tồn đọng trong hàng đợi (0 pod khi rảnh, tối đa `productWorker.keda.maxReplicas`).
Chạy trên VM (nơi `kubectl` trỏ tới cụm price-bot):
```bash
helm repo add kedacore https://kedacore.github.io/charts
helm repo update
helm install keda kedacore/keda --namespace keda --create-namespace --version 2.21.1
kubectl -n keda rollout status deploy/keda-operator --timeout=180s
kubectl get crd scaledobjects.keda.sh   # phải có CRD này trước khi bật cờ
```
Sau đó đặt `productWorker.keda.enabled: true` trong `values.yaml`. Khi cờ bật, Deployment không ghi `replicas`
(KEDA quản số pod, ArgoCD không giành lại). Nếu bật cờ khi chưa cài KEDA, ArgoCD sẽ báo lỗi
`no matches for kind "ScaledObject"`.

## Đăng nhập & cảnh báo giá (giai đoạn 3)
- `auth.devLogin: true` — bật ô "Đăng nhập thử (dev)" bằng Telegram `chat_id` trên trang `/login`. **Chỉ dùng ở cụm dev**:
  API từ chối khởi động nếu `env: production` mà cờ này bật.
- `auth.botUsername` — username bot (không có `@`) cho Telegram Login Widget. Widget chỉ chạy trên domain đã đăng ký với
  BotFather bằng `/setdomain`, nên không chạy trên `pricebot.local`; ở cụm VM dùng đăng nhập thử.
- `auth.cookieSecure: true` khi website chạy HTTPS.
- `publicBaseUrl` — địa chỉ website (vd `http://pricebot.local:30080`) để tin Telegram có dòng "Lịch sử giá".
- `notifier.enabled: true` — gửi tin cảnh báo. Không cần secret mới: notifier dùng `BOT_TOKEN` trong `price-bot-secret`.
- Session đăng nhập lưu trong bảng Postgres `sessions` (chỉ lưu hash), nằm sẵn trong backup hằng đêm.

## Dashboard Grafana "Product tracker" (giai đoạn 4)
- `templates/grafana-dashboard.yaml` tạo ConfigMap `price-bot-grafana-dashboard` ở namespace `monitoring`, nhãn
  `grafana_dashboard: "1"`; sidecar của Grafana (kube-prometheus-stack) tự nạp, không phải import tay.
- Nội dung nằm ở `charts/price-bot/dashboards/product-tracker.json`. Sửa dashboard trên Grafana xong muốn giữ lại thì
  Export → JSON rồi chép đè file này (sửa trực tiếp trên Grafana sẽ bị ghi đè khi ConfigMap đổi).
- Tắt bằng `grafanaDashboard.enabled: false`.

## HPA cho API (giai đoạn 4, mặc định tắt)
HPA theo CPU cần **metrics-server**, mà kubeadm không cài sẵn. Kiểm tra trên VM:
```bash
kubectl top nodes
```
- Ra bảng CPU/RAM → đã có, bật được `api.hpa.enabled: true`.
- Báo `Metrics API not available` → cài metrics-server (kubelet của kubeadm dùng chứng chỉ tự ký nên cần cờ
  `--kubelet-insecure-tls`):
```bash
kubectl apply -f https://github.com/kubernetes-sigs/metrics-server/releases/latest/download/components.yaml
kubectl -n kube-system patch deployment metrics-server --type=json \
  -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
kubectl -n kube-system rollout status deployment metrics-server
kubectl top nodes   # chờ ~1 phút sau khi rollout xong
```
Khi HPA bật, Deployment `price-bot-api` không còn trường `replicas` (để ArgoCD không kéo số pod về 1);
`api.minReplicas/maxReplicas/cpuUtilization` chỉnh trong `api.hpa`.

## Lệnh bot theo dõi giá (giai đoạn 4)
- `/watch <link> [giá]`, `/mywatches`, `/unwatch <id>`: tạo/xem/bỏ theo dõi ngay trong Telegram.
- Bot cần `REDIS_QUEUE_URL` (đẩy job cào sản phẩm mới) và `PUBLIC_BASE_URL` (link "Lịch sử giá"), chart đã thêm vào
  Deployment `price-bot`. Không cần secret mới.

## Máy đọc Shopee (giai đoạn 5a)
Shopee chặn mọi truy cập tự động, nên giá Shopee do một **máy đọc** gửi về: một máy Windows luôn bật, chạy Chrome
thật đã đăng nhập tài khoản Shopee phụ, cài extension trong `price-bot-app/extension` (cách dựng: README của app).
Phía cụm chỉ cần token cho máy đọc, đặt trong Secret riêng (không vào Git) và chỉ api đọc được:

```bash
# Trên VM. Sinh token, lưu lại để nhập vào extension (trang Tùy chọn)
TOKEN=$(openssl rand -hex 32); echo "$TOKEN"
kubectl -n price-bot create secret generic price-bot-agent --from-literal=AGENT_TOKEN="$TOKEN"
kubectl -n price-bot rollout restart deploy/price-bot-api
```
- Chưa có Secret: `/api/agent/*` trả 404 (tính năng tắt), các sàn khác không bị ảnh hưởng.
- Đổi token: `kubectl -n price-bot delete secret price-bot-agent`, tạo lại, restart api, nhập token mới vào extension.
- Giới hạn (khối `shopee:` trong `values.yaml`): 400 trang/ngày, cách nhau ≥ 20 giây, mỗi sản phẩm đang theo dõi
  đọc 3 giờ/lần (tự giãn khi nhiều sản phẩm), tối đa 5 sản phẩm Shopee/người.
- Cảnh báo: `ShopeeAgentOffline` (không heartbeat > 30 phút), `ShopeeAgentBlocked` (captcha/mất đăng nhập > 10 phút).
  Dashboard "Product tracker" có hàng **Shopee agent**. Bot cũng nhắn `ADMIN_CHAT_ID` khi máy đọc bị chặn.

## Kiểm tra chart cục bộ
```bash
python scripts/check_chart.py   # cần Docker + PyYAML; chạy helm lint/template và kiểm tra các ràng buộc
```

## Khai báo lên ArgoCD
Sửa `<GITHUB_USERNAME>` trong file `argocd-application.yaml` rồi chạy trên máy ảo K8s:
```bash
kubectl apply -f argocd-application.yaml
```
