#!/bin/bash

# Build the container image of the agent and push it to ECR.
#
# Usage: bash build_and_push.sh <region> <repository-uri>
#
#   region          AWS region of the ECR repository, which is also the region used by the agent
#   repository-uri  URI of the ECR repository, <account-id>.dkr.ecr.<region>.amazonaws.com/<repository-name>
#
# Requires Docker and the AWS CLI. The ECR repository must already exist.

set -euo pipefail

if [ "$#" -ne 2 ]; then
  echo "Usage: bash build_and_push.sh <region> <repository-uri>" >&2
  exit 1
fi

region="$1"
repository_uri="$2"

# ECR registry, which is the part of the repository URI before the repository name
registry="${repository_uri%%/*}"

# Run from the directory of this script, where the Dockerfile is
cd "$(dirname "$0")"

# Log in to ECR
aws ecr get-login-password --region "$region" | docker login --username AWS --password-stdin "$registry"

# Build the container image, setting the AWS region used by the agent, and push it to the repository
docker buildx build \
  --platform linux/arm64 \
  --build-arg AWS_REGION="$region" \
  -t "$repository_uri:latest" \
  --push \
  .
