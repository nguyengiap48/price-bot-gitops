# price-bot-gitops

Repository chứa **Helm Chart** quản lý toàn bộ tài nguyên Kubernetes của hệ thống `price-bot` dành cho **ArgoCD**.

## Thành phần trong Helm Chart (`charts/price-bot`)
- `templates/postgres.yaml`: PostgreSQL 16 StatefulSet kèm PersistentVolumeClaim (`2Gi` trên `local-path`).
- `templates/redis.yaml`: Redis 7 Deployment & Service dùng làm Cache và chống spam cảnh báo.
- `templates/bot-deployment.yaml`: Deployment chạy Telegram Bot (`Recreate` strategy tránh xung đột Long Polling).
- `templates/crawler-cronjob.yaml`: CronJob tự động chạy tiến trình cào dữ liệu mỗi 10 phút.

## Khai báo lên ArgoCD
Sửa `<GITHUB_USERNAME>` trong file `argocd-application.yaml` rồi chạy trên máy ảo K8s:
```bash
kubectl apply -f argocd-application.yaml
```
