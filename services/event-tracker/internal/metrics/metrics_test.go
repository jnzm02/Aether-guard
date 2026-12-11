package metrics

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

func TestRouteLabelIsBounded(t *testing.T) {
	for path, want := range map[string]string{
		"/": "/", "/api/events": "/api/events", "/health": "/health", "/metrics": "/metrics",
		"/.env": "other", "/wp-login.php": "other", "/api/events/": "other", "/api/events/x": "other",
	} {
		if got := RouteLabel(path); got != want {
			t.Errorf("RouteLabel(%q) = %q, want %q", path, got, want)
		}
	}
	if got := MethodLabel("PROPFIND"); got != "other" {
		t.Errorf("MethodLabel(PROPFIND) = %q, want other", got)
	}
}

// A scanner probing many distinct URLs must not create a series per URL.
func TestScannerTrafficDoesNotGrowSeries(t *testing.T) {
	HTTPRequestsTotal.Reset()
	HTTPRequestDuration.Reset()
	h := Middleware(http.NotFoundHandler())
	for i := 0; i < 500; i++ {
		req := httptest.NewRequest("GET", fmt.Sprintf("/probe-%d/.env", i), nil)
		h.ServeHTTP(httptest.NewRecorder(), req)
	}
	req := httptest.NewRequest("FOO", "/health", nil)
	h.ServeHTTP(httptest.NewRecorder(), req)

	if n := testutil.CollectAndCount(HTTPRequestsTotal); n != 2 {
		t.Fatalf("requests_total has %d series after 500 distinct probe URLs, want 2", n)
	}
	if got := testutil.ToFloat64(HTTPRequestsTotal.WithLabelValues("GET", "other", "404")); got != 500 {
		t.Fatalf("other/404 count = %v, want 500", got)
	}
}
