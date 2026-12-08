{{/*
Pod template shared by the Deployment and the Argo Rollouts Rollout, so the two can never drift apart.
*/}}
{{- define "iris.podTemplate" -}}
metadata:
  labels:
    app: {{ .Release.Name }}
spec:
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
  containers:
    - name: iris-api
      image: "{{ .Values.image.repository }}:{{ .Values.image.tag }}"
      {{- with .Values.env }}
      env:
        {{- range $k, $v := . }}
        - name: {{ $k }}
          value: {{ $v | quote }}
        {{- end }}
      {{- end }}
      ports:
        - containerPort: {{ .Values.service.targetPort }}
      readinessProbe:
        httpGet:
          path: /readyz
          port: {{ .Values.service.targetPort }}
        initialDelaySeconds: 3
        periodSeconds: 5
      livenessProbe:
        httpGet:
          path: /healthz
          port: {{ .Values.service.targetPort }}
        initialDelaySeconds: 10
        periodSeconds: 10
      resources:
        {{- toYaml .Values.resources | nindent 8 }}
{{- end -}}
