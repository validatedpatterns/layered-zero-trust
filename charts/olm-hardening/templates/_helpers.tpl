{{- define "olm-hardening.jobSpec" -}}
backoffLimit: 1
activeDeadlineSeconds: {{ .Values.activeDeadlineSeconds }}
template:
  spec:
    serviceAccountName: olm-hardening
    restartPolicy: Never
    securityContext:
      runAsNonRoot: true
      seccompProfile:
        type: RuntimeDefault
    containers:
      - name: disable-role-aggregation
        image: {{ .Values.image | quote }}
        imagePullPolicy: {{ .Values.imagePullPolicy | quote }}
        securityContext:
          allowPrivilegeEscalation: false
          capabilities:
            drop: [ALL]
        resources:
          {{- toYaml .Values.resources | nindent 10 }}
        command: ["/bin/bash", "-c"]
        args:
          - |
            {{- .Files.Get "files/disable-role-aggregation.sh" | nindent 12 }}
        env:
          - name: VERIFY_TIMEOUT_SECONDS
            value: {{ .Values.verifyTimeoutSeconds | quote }}
{{- end -}}
