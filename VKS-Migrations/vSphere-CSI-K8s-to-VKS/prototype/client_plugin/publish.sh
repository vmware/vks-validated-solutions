#!/usr/bin/env bash
# Build the tag's source, publish its Carvel bundle, and render the installable Service definition.
if [[ ${BASH_SOURCE[0]} != "$0" ]]; then return 0; fi
set -euo pipefail

cd "$(dirname "$0")/.."
repo=${1:?Supply the target OCI repository without a tag}
service_version=$(ytt -f service/installer --data-values-inspect -o json | jq -er .serviceVersion)
plugin_version=$(python3 -B -c 'from client_plugin.register import VERSION; print(VERSION)')
# Peel annotated release tags to the commit that Actions checked out.
revision=$(git rev-parse --verify "${GITHUB_SHA}^{commit}")
version_pattern='^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$'
if [[ ! $service_version =~ $version_pattern || ! $plugin_version =~ $version_pattern ||
      $GITHUB_REF_NAME != "vks-migrations-v$service_version" ||
      ! $revision =~ ^[a-f0-9]{40}$ || $(git rev-parse HEAD) != "$revision" ]]; then
    echo "Expected a vks-migrations-v<SERVICE_VERSION> tag on the checked-out release commit." >&2
    exit 1
fi

stage=$(mktemp -d "$RUNNER_TEMP/vks-release.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
service_tag="$repo:$service_version"
image_tag="$repo:plugin-$plugin_version-$revision"

# Only an explicitly absent tag permits a new push. An authentication or network failure stops the job.
resolve_if_present() {
    if imgpkg tag resolve -i "$1" 2>"$stage/registry.log"; then
        return 0
    fi
    if ! grep -Eq 'MANIFEST_UNKNOWN|NAME_UNKNOWN' "$stage/registry.log"; then
        cat "$stage/registry.log" >&2
        return 1
    fi
}

bundle_ref=$(resolve_if_present "$service_tag")
if [[ -z $bundle_ref ]]; then
    image_ref=$(resolve_if_present "$image_tag")
    if [[ -z $image_ref ]]; then
        docker buildx build --platform linux/amd64 --provenance=false --sbom=false --target client-plugin \
            --label "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
            --label "org.opencontainers.image.revision=$revision" \
            --label "org.opencontainers.image.version=$plugin_version" \
            --file console/Dockerfile --tag "$image_tag" --metadata-file "$stage/build.json" --push ..
        image_ref=$(imgpkg tag resolve -i "$image_tag")
        test "$image_ref" = "$repo@$(jq -er '."containerimage.digest"' "$stage/build.json")"
    else
        # A previous attempt can have finished the image push before publishing the bundle.
        docker pull --platform linux/amd64 "$image_ref"
        test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image_ref")" = "$revision"
        test "$(docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.version"}}' "$image_ref")" = "$plugin_version"
    fi

    mkdir -p "$stage/bundle/config" "$stage/bundle/.imgpkg"
    cp service/config/{values,plugin,service,console}.yaml config/fcdhandoffs.yaml "$stage/bundle/config/"
    printf '%s\n' "$revision" > "$stage/bundle/source-revision"
    # Keep the package's default image as the lookup key so no image override is needed after relocation.
    ytt -f "$stage/bundle/config" -v namespace=svc-example \
        --data-value-yaml handoffEnabled=false --data-value-yaml pluginEnabled=true > "$stage/deployment.yaml"
    image_key=$(ytt -f service/config --data-values-inspect -o json | jq -er .pluginImage)
    jq -n --arg key "$image_key" --arg image "$image_ref" '{
        apiVersion:"kbld.k14s.io/v1alpha1", kind:"Config",
        overrides:[{image:$key, newImage:$image, preresolved:true}]
    }' > "$stage/overrides.yaml"
    kbld -f "$stage/deployment.yaml" -f "$stage/overrides.yaml" \
        --imgpkg-lock-output "$stage/bundle/.imgpkg/images.yml" > "$stage/locked.yaml"
    imgpkg push -b "$service_tag" -f "$stage/bundle" \
        --labels "org.opencontainers.image.source=$GITHUB_SERVER_URL/$GITHUB_REPOSITORY" \
        --labels "org.opencontainers.image.revision=$revision" --lock-output "$stage/bundle-lock.yaml"
    bundle_ref=$(imgpkg tag resolve -i "$service_tag")
    ytt -f "$stage/bundle-lock.yaml" -o json | jq -e --arg ref "$bundle_ref" '.bundle.image == $ref' >/dev/null
fi

# Reruns can regenerate an expired Actions artifact. An existing version must belong to this same commit.
imgpkg pull -b "$bundle_ref" -o "$stage/readback"
if [[ ! -f $stage/readback/source-revision || $(cat "$stage/readback/source-revision") != "$revision" ]]; then
    echo "Service $service_version already belongs to a different release. Choose a new version." >&2
    exit 1
fi
image_ref=$(imgpkg tag resolve -i "$image_tag")
ytt -f service/installer -v bundle="$bundle_ref" > "$RUNNER_TEMP/service.yaml"
installer_key=$(ytt -f "$RUNNER_TEMP/service.yaml" -o json |
    jq -er 'select(.kind == "Package") | .spec.valuesSchema.openAPIv3.properties.pluginImage.default')
ytt -f "$stage/readback/.imgpkg/images.yml" -o json |
    jq -e --arg ref "$image_ref" --arg key "$installer_key" \
        '(.images | length) == 1 and .images[0].image == $ref and .images[0].annotations["kbld.carvel.dev/id"] == $key' >/dev/null
printf 'Supervisor Service %s: `%s`\n\nLinux/amd64 plug-in %s: `%s`\n' \
    "$service_version" "$bundle_ref" "$plugin_version" "$image_ref" >> "$GITHUB_STEP_SUMMARY"
