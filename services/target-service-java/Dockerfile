# ── Build stage ───────────────────────────────────────────────────────────────
# Unlike the Go service, the build context is THIS directory only
# (services/target-service-java) — there is no sibling SDK/module to include.
#     docker build -t aether-guard/target-service-java services/target-service-java
FROM maven:3.9-eclipse-temurin-21 AS builder

WORKDIR /build

# Maven Central rate-limits CI runners (HTTP 429 "Too Many Requests"), which
# failed the CI stack build several times. Retry with backoff: artifacts already
# downloaded stay in ~/.m2 within the same RUN, so each attempt resumes.
SHELL ["/bin/bash", "-c"]
ARG MVN_ATTEMPTS=5

# Dependency layer (cached until pom.xml changes).
COPY pom.xml ./
RUN for i in $(seq 1 "$MVN_ATTEMPTS"); do \
      mvn -q -B -DskipTests dependency:go-offline && exit 0; \
      echo "dependency download failed (attempt $i/$MVN_ATTEMPTS), retrying in $((i * 15))s" >&2; \
      sleep $((i * 15)); \
    done; exit 1

# Sources + package (may still fetch plugins go-offline missed, so retry too).
COPY src ./src
RUN for i in $(seq 1 "$MVN_ATTEMPTS"); do \
      mvn -q -B -DskipTests package && exit 0; \
      echo "package failed (attempt $i/$MVN_ATTEMPTS), retrying in $((i * 15))s" >&2; \
      sleep $((i * 15)); \
    done; exit 1

# ── Runtime stage ──────────────────────────────────────────────────────────────
FROM eclipse-temurin:21-jre

LABEL org.opencontainers.image.title="aether-guard/target-service-java" \
      org.opencontainers.image.description="JVM analog of the Go target-service — an intentionally breakable Spring Boot microservice for SRE chaos demos" \
      org.opencontainers.image.version="1.0.0"

WORKDIR /app
COPY --from=builder /build/target/target-service-java-*.jar /app/app.jar

EXPOSE 8085

ENTRYPOINT ["java", "-jar", "/app/app.jar"]
