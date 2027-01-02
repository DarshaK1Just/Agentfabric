package debt

import (
	"encoding/json"
	"strings"
	"testing"
)

// The expected values were produced by the Python Settler. tests/test_settled_key.py checks the same ones from that side.
func TestKeyMatchesPython(t *testing.T) {
	for name, want := range map[string]string{
		"refund:A17":            "0b353421330ed0696495dbf6b340a2108f8e84c470d998135edaebde8787cfb2",
		"é<&>\"\\\n\t\x7f\x01😀": "6af653f948accc9629898ef15f366a8182710acf8bfb3d30edc42b4bee6328c4",
	} {
		if got := Key("default", name); got != want {
			t.Errorf("%q: got %s want %s", name, got, want)
		}
	}
	if Key("a", "b:c") == Key("a:b", "c") {
		t.Error("two different debts share a key")
	}
}

func TestCanonical(t *testing.T) {
	got, err := Canonical([]byte(` {"b": 1, "a": "é<&>", "c": [1, -2, null, true, {}]} `))
	if err != nil || string(got) != `{"a":"\u00e9<&>","b":1,"c":[1,-2,null,true,{}]}` {
		t.Fatalf("%s %v", got, err)
	}
	for _, bad := range []string{``, `{`, `{"a":1.5}`, `{"a":1e3}`, `{"a":-0}`, `{"a":1,"a":2}`, `{} {}`, `{"a":"\ud800"}`, "{\"a\":\"\xff\"}",
		`{"a":"\u0000"}`, strings.Repeat(`{"a":`, 30) + "1" + strings.Repeat("}", 30), `{"a":"` + strings.Repeat("x", MaxTerms) + `"}`} {
		if got, err := Canonical([]byte(bad)); err == nil {
			t.Errorf("%.40q was accepted as %.40s", bad, got)
		}
	}
}

func TestCheck(t *testing.T) {
	for _, r := range []Request{{Debt: "d", Terms: json.RawMessage(`{}`)}, {Namespace: "n", Terms: json.RawMessage(`{}`)}, {Namespace: "n", Debt: "d", Terms: json.RawMessage(`[1]`)},
		{Namespace: "n", Debt: "d"}, {Namespace: "n", Debt: strings.Repeat("x", 257), Terms: json.RawMessage(`{}`)}} {
		if r.Check() == nil {
			t.Errorf("%+v was accepted", r)
		}
	}
}
