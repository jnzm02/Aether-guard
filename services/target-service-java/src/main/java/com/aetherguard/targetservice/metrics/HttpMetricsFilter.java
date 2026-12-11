package com.aetherguard.targetservice.metrics;

import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Timer;
import jakarta.servlet.FilterChain;
import jakarta.servlet.ServletException;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.springframework.core.annotation.Order;
import org.springframework.stereotype.Component;
import org.springframework.web.filter.OncePerRequestFilter;
import org.springframework.web.servlet.HandlerMapping;

import java.io.IOException;
import java.util.Set;

/**
 * Records the two golden-signal HTTP meters on every request:
 * <ul>
 *   <li>{@code aether_guard_http_requests_total{method,path,status_code}} — a counter</li>
 *   <li>{@code aether_guard_http_request_duration_seconds{method,path}} — a histogram
 *       whose buckets are pinned by {@link MetricsConfig}</li>
 * </ul>
 *
 * <p>The scrape endpoint ({@code /metrics}) and actuator paths are skipped, so a
 * Prometheus scrape does not inflate the request counters — matching the Go
 * service, which does not wrap {@code /metrics} in its metrics middleware.
 *
 * <p>Label values are bounded: {@code path} is the matched route pattern (never
 * the raw URI) and unknown methods become {@code other}. Labelling by the raw
 * URI gives every scanner-probed URL ({@code /.env}, {@code /wp-login.php}, …)
 * its own time series; that unbounded cardinality OOM-looped Prometheus in prod
 * via the Go event-tracker (Dec 2026).
 */
@Component
@Order(1)
public class HttpMetricsFilter extends OncePerRequestFilter {

    private static final Set<String> KNOWN_METHODS =
            Set.of("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS");

    private final MeterRegistry registry;

    /** The matched route pattern, or {@code other} when no handler matched. */
    static String routeLabel(HttpServletRequest request) {
        Object pattern = request.getAttribute(HandlerMapping.BEST_MATCHING_PATTERN_ATTRIBUTE);
        return pattern instanceof String p && !p.isEmpty() ? p : "other";
    }

    static String methodLabel(String method) {
        return KNOWN_METHODS.contains(method) ? method : "other";
    }

    public HttpMetricsFilter(MeterRegistry registry) {
        this.registry = registry;
    }

    @Override
    protected boolean shouldNotFilter(HttpServletRequest request) {
        String path = request.getRequestURI();
        return path.equals("/metrics") || path.startsWith("/actuator");
    }

    @Override
    protected void doFilterInternal(HttpServletRequest request,
                                    HttpServletResponse response,
                                    FilterChain filterChain) throws ServletException, IOException {
        long start = System.nanoTime();
        try {
            filterChain.doFilter(request, response);
        } finally {
            long elapsedNanos = System.nanoTime() - start;
            String method = methodLabel(request.getMethod());
            String path = routeLabel(request);
            String status = Integer.toString(response.getStatus());

            registry.counter("aether_guard.http.requests",
                    "method", method,
                    "path", path,
                    "status_code", status).increment();

            Timer.builder(MetricsConfig.HTTP_REQUEST_DURATION)
                    .description("HTTP request latency histogram. SLO: p99 < 200ms.")
                    .tags("method", method, "path", path)
                    .register(registry)
                    .record(elapsedNanos, java.util.concurrent.TimeUnit.NANOSECONDS);
        }
    }
}
