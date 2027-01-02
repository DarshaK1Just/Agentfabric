package api

import (
	"net/http"
	"testing"

	"github.com/prometheus/client_golang/prometheus/testutil"
)

// Callers cannot make new series by asking for new addresses.
func TestRouteLabels(t *testing.T) {
	h := (&Server{Token: "0123456789abcdef", Room: make(chan struct{}, 1)}).Handler()
	before := testutil.CollectAndCount(served)
	for _, path := range []string{"/nope/1", "/nope/2", "/nope/3"} {
		if code, _ := call(h, http.MethodGet, path, "0123456789abcdef", ""); code != http.StatusNotFound {
			t.Fatal(code)
		}
	}
	if got := testutil.CollectAndCount(served) - before; got != 1 {
		t.Errorf("three unknown addresses made %d series", got)
	}
}
