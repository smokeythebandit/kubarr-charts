{{- define "recyclarr.name" -}}{{ include "kubarr-common.name" . }}{{- end }}
{{- define "recyclarr.fullname" -}}{{ include "kubarr-common.fullname" . }}{{- end }}
{{- define "recyclarr.chart" -}}{{ include "kubarr-common.chart" . }}{{- end }}
{{- define "recyclarr.labels" -}}{{ include "kubarr-common.labels" . }}{{- end }}
{{- define "recyclarr.selectorLabels" -}}{{ include "kubarr-common.selectorLabels" . }}{{- end }}
{{- define "recyclarr.serviceAccountName" -}}{{ include "kubarr-common.serviceAccountName" . }}{{- end }}

{{/* The environment variable each instance's API key arrives in. Derived, so a
     values change cannot leave the Secret reference and the config disagreeing. */}}
{{- define "recyclarr.apiKeyEnv" -}}
{{- printf "%s_API_KEY" (.service | upper) -}}
{{- end }}

{{/* True only when an instance is both enabled and pointed at a Secret. An
     instance without a key cannot sync, so it is rendered commented out rather
     than failing every run. */}}
{{- define "recyclarr.instanceActive" -}}
{{- $i := .instance -}}
{{- if and $i.enabled (ne (default "" (default dict $i.apiKeySecret).name) "") -}}true{{- end -}}
{{- end }}

{{/* The 8.x CronJob settings a user may still carry in their values. Only
     the schedule and the suspend switch still mean something. */}}
{{- define "recyclarr.legacyCronJob" -}}
{{- toYaml (default dict .Values.recyclarr.cronJob) -}}
{{- end }}

{{/* The cron expression the server schedules syncs with: an 8.x
     cronJob.schedule wins, so an upgrade keeps the schedule it had. */}}
{{- define "recyclarr.scheduleCron" -}}
{{- $legacy := include "recyclarr.legacyCronJob" . | fromYaml -}}
{{- default (default dict .Values.recyclarr.schedule).cron $legacy.schedule -}}
{{- end }}

{{/* Whether the server's built-in schedule runs. Off while no instance is
     live (every run would fail with nothing to sync) and while an 8.x
     cronJob.suspend=true is still set. */}}
{{- define "recyclarr.scheduleEnabled" -}}
{{- $legacy := include "recyclarr.legacyCronJob" . | fromYaml -}}
{{- $anyActive := false -}}
{{- range $service, $instance := .Values.recyclarr.instances -}}
{{- if eq (include "recyclarr.instanceActive" (dict "instance" $instance)) "true" -}}{{- $anyActive = true -}}{{- end -}}
{{- end -}}
{{- if and (default dict .Values.recyclarr.schedule).enabled $anyActive (ne (toString $legacy.suspend) "true") -}}true{{- end -}}
{{- end }}

{{/* The Secret holding the server API key. */}}
{{- define "recyclarr.apiKeySecret" -}}
{{- default (printf "%s-api-key" (include "recyclarr.fullname" .)) .Values.recyclarr.apiKey.existingSecret -}}
{{- end }}

{{/* Reject anything recyclarr cannot start or sync with. Its server stops at
     startup on an invalid config, so these fail at render time instead. */}}
{{- define "recyclarr.validate" -}}
{{- $cron := include "recyclarr.scheduleCron" . -}}
{{- if not (regexMatch "^[^\\s]+(\\s+[^\\s]+){4,5}$" (trim $cron)) -}}
{{- fail "recyclarr.schedule.cron must be a cron expression string" -}}
{{- end -}}
{{- $timeout := .Values.recyclarr.syncTimeout -}}
{{- if not (and (or (kindIs "float64" $timeout) (kindIs "int64" $timeout) (kindIs "int" $timeout)) (eq (float64 $timeout) (float64 (int $timeout))) (ge (int $timeout) 1)) -}}
{{- fail "recyclarr.syncTimeout must be a whole number of minutes, at least 1" -}}
{{- end -}}
{{- if not (regexMatch "^[A-Za-z0-9_.-]+$" (toString .Values.recyclarr.apiKey.key)) -}}
{{- fail "recyclarr.apiKey.key must be a Secret key name" -}}
{{- end -}}
{{- range $key, $_ := .Values.recyclarr.env -}}
{{- if hasPrefix "RECYCLARR_" $key -}}
{{- fail (printf "recyclarr.env.%s is set by the chart; use recyclarr.apiKey and the storage values instead" $key) -}}
{{- end -}}
{{- end -}}
{{- range $service, $instance := .Values.recyclarr.instances -}}
{{- if not (has $service (list "radarr" "sonarr")) -}}
{{- fail (printf "recyclarr.instances.%s is not supported; recyclarr syncs radarr and sonarr only" $service) -}}
{{- end -}}
{{- if not (regexMatch "^[A-Za-z0-9][A-Za-z0-9_-]*$" (toString $instance.name)) -}}
{{- fail (printf "recyclarr.instances.%s.name must be a simple instance name" $service) -}}
{{- end -}}
{{- if and $instance.enabled (not (hasPrefix "http://" (toString $instance.baseUrl))) (not (hasPrefix "https://" (toString $instance.baseUrl))) -}}
{{- fail (printf "recyclarr.instances.%s.baseUrl must be an http(s) URL" $service) -}}
{{- end -}}
{{- end -}}
{{- end }}

{{/* One service's block of recyclarr.yml. Commented out verbatim while the
     instance has no API key Secret, so the shape a user has to fill in is the
     shape the chart would have rendered. */}}
{{- define "recyclarr.instanceConfig" -}}
{{- $service := .service -}}
{{- $i := .instance -}}
{{- $p := ternary "" "# " (eq (include "recyclarr.instanceActive" .) "true") -}}
#
# {{ $service | title }} -- instance {{ $i.name }}
#
{{- if $p }}
{{- if not $i.enabled }}
# Disabled: set recyclarr.instances.{{ $service }}.enabled=true, and point
# apiKeySecret.name at a Secret holding {{ $service }}'s API key, to render this
# block live.
{{- else }}
# Not synced yet: set recyclarr.instances.{{ $service }}.apiKeySecret.name to a
# Secret holding {{ $service }}'s API key and this block is rendered live.
{{- end }}
{{- end }}
{{ $p }}{{ $service }}:
{{ $p }}  {{ $i.name }}:
{{ $p }}    base_url: {{ $i.baseUrl }}
{{ $p }}    # Read from the environment, which the Deployment fills from a Secret.
{{ $p }}    api_key: !env_var {{ include "recyclarr.apiKeyEnv" (dict "service" $service) }}
{{ $p }}    quality_definition:
{{ $p }}      type: {{ $i.qualityDefinition }}
{{ $p }}    quality_profiles:
{{- range $profile := $i.qualityProfiles }}
{{ $p }}      - trash_id: {{ $profile.trash_id }}{{ with $profile.name }}  # {{ . }}{{ end }}
{{ $p }}        # Matches the TRaSH templates: scores the guide does not mention
{{ $p }}        # are reset instead of being left behind from a previous sync.
{{ $p }}        reset_unmatched_scores:
{{ $p }}          enabled: true
{{- end }}
{{ $p }}    # Custom format groups are not synced by default: each one rewrites
{{ $p }}    # scoring across every profile it touches. Pick the groups you want
{{ $p }}    # from https://recyclarr.dev/guide/cf-groups/ and list them here.
{{ $p }}    # custom_format_groups:
{{ $p }}    #   add:
{{ $p }}    #     - trash_id: <group id from the page above>
{{- end }}

{{/*
Whether the state directory (/state) is backed by the private claim. False
means an emptyDir: recyclarr adopts matching resources on its next sync, so
the claim is opt-in (see storage.config in values.yaml).
*/}}
{{- define "recyclarr.configPersistent" -}}
{{- $config := default dict .Values.storage.config -}}
{{- if or $config.create (ne (default "" $config.existingClaim) "") -}}true{{- end -}}
{{- end -}}
