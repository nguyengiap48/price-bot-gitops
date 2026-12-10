{{- define "price-bot.labels" -}}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/part-of: price-bot-system
{{- end -}}

{{- /* Env chung cho thành phần dùng hàng đợi redis-queue và cào sàn (api, scheduler, product worker) */}}
{{- define "price-bot.queueEnv" -}}
- name: REDIS_QUEUE_URL
  value: "redis://redis-queue:6379/0"
- name: SHOP_MIN_INTERVAL_SECONDS
  value: {{ .Values.shops.minIntervalSeconds | quote }}
- name: SHOP_USER_AGENT
  value: {{ .Values.shops.userAgent | quote }}
- name: TGDD_PROVINCE_ID
  value: {{ .Values.shops.tgddProvinceId | quote }}
{{- end -}}
