FROM golang:1.25.11 AS build
WORKDIR /src
COPY go.mod go.sum ./
RUN go mod download
COPY cmd/ cmd/
COPY internal/ internal/
RUN CGO_ENABLED=0 go build -mod=readonly -trimpath -o /out/controller ./cmd/controller && \
    CGO_ENABLED=0 go build -mod=readonly -trimpath -o /out/fcd-restore-plugin ./cmd/restore-plugin

FROM gcr.io/distroless/static-debian12:nonroot AS controller
COPY --from=build /out/controller /controller
ENTRYPOINT ["/controller"]

FROM busybox:1.37 AS restore-plugin
COPY --from=build /out/fcd-restore-plugin /fcd-restore-plugin
ENTRYPOINT ["/bin/cp", "/fcd-restore-plugin", "/target/fcd-restore-plugin"]
