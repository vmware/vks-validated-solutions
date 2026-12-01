# Use vSphere-CSI-K8s-to-VKS as the build context to include the original script.
ARG KUBECTL_VERSION=v1.35.0
FROM --platform=$BUILDPLATFORM golang:1.25.11 AS verifier
ARG TARGETARCH
WORKDIR /src
COPY prototype/go.mod prototype/go.sum ./
RUN go mod download
COPY prototype/cmd/controller ./cmd/controller
COPY prototype/internal ./internal
RUN CGO_ENABLED=0 GOOS=linux GOARCH=$TARGETARCH go build -mod=readonly -trimpath -o /out/fcd-handoff ./cmd/controller

# Both projects publish target-platform binaries. BuildKit can assemble the
# runtime on an ARM workstation without executing a foreign package manager.
FROM registry.k8s.io/kubectl:${KUBECTL_VERSION} AS kubectl
FROM ghcr.io/jqlang/jq:1.8.2 AS jq
FROM python:3.12-slim-bookworm AS migration-runtime
COPY --from=kubectl /bin/kubectl /usr/local/bin/kubectl
COPY --from=jq /jq /usr/local/bin/jq
COPY --from=jq /COPYING /usr/local/share/doc/jq/COPYING
COPY --from=verifier /out/fcd-handoff /usr/local/bin/fcd-handoff
WORKDIR /app/prototype
COPY prototype/console/*.py ./console/
COPY prototype/console/static ./console/static
COPY prototype/config/from-evidence.jq ./config/
COPY scripts/zero-copy-migration-poc-script.sh /app/scripts/
ENV PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
USER 65532:65532

# govc prepares a blank fixture only on routes configured for registration tests.
FROM vmware/govc:v0.56.0 AS govc
FROM migration-runtime AS client-plugin
COPY --from=govc /govc /usr/local/bin/govc
COPY prototype/sso_probe/*.py ./sso_probe/
COPY prototype/client_plugin/*.py ./client_plugin/
COPY prototype/client_plugin/web ./client_plugin/web
ENTRYPOINT ["python3", "-m", "client_plugin.server"]

# Keep the workstation/port-forwarded console as the default build target.
FROM migration-runtime AS console
ENTRYPOINT ["python3", "-m", "console.server"]
