// Package debt names what is owed. The name, not the call, is what gets settled once.
package debt

import (
	"bytes"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"sort"
	"strings"
	"unicode/utf8"

	"go.opentelemetry.io/otel/trace"
)

const (
	MaxTerms = 16 << 10
	maxDepth = 16
	maxName  = 256
)

// Request asks for one debt to be settled on exact terms.
type Request struct {
	Namespace string            `json:"namespace"`
	Debt      string            `json:"debt"`
	Terms     json.RawMessage   `json:"terms"`
	Trace     trace.SpanContext `json:"-"` // how this copy of the request is traced; no part of the debt
}

// Check validates a request and puts its terms in canonical form, so equal terms are equal bytes.
func (r *Request) Check() error {
	for label, v := range map[string]string{"namespace": r.Namespace, "debt": r.Debt} {
		if v == "" || len(v) > maxName || !cleanText(v) {
			return fmt.Errorf("%s must be 1 to %d bytes of valid text", label, maxName)
		}
	}
	terms, err := Canonical(r.Terms)
	if err != nil {
		return fmt.Errorf("terms: %w", err)
	}
	if terms[0] != '{' {
		return errors.New("terms: must be a JSON object")
	}
	r.Terms = terms
	return nil
}

// Key is the idempotency key. It is byte for byte the key the Python Settler derives, so both protect the same debt.
func Key(namespace, name string) string {
	var b strings.Builder
	b.WriteByte('[')
	quote(&b, namespace)
	b.WriteByte(',')
	quote(&b, name)
	b.WriteByte(']')
	sum := sha256.Sum256([]byte(b.String()))
	return hex.EncodeToString(sum[:])
}

func (r Request) Key() string { return Key(r.Namespace, r.Debt) }

// Canonical returns sorted, spaceless ASCII JSON. It refuses anything that two readers could understand differently:
// repeated names, broken text, and numbers that are not plain integers (send money in the smallest unit, or as text).
func Canonical(raw []byte) ([]byte, error) {
	if len(raw) == 0 {
		return nil, errors.New("missing")
	}
	if len(raw) > MaxTerms {
		return nil, fmt.Errorf("larger than %d bytes", MaxTerms)
	}
	if !utf8.Valid(raw) {
		return nil, errors.New("not valid UTF-8")
	}
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var b strings.Builder
	if err := value(dec, &b, 0); err != nil {
		return nil, err
	}
	if _, err := dec.Token(); err != io.EOF {
		return nil, errors.New("more than one JSON value")
	}
	return []byte(b.String()), nil
}

func value(dec *json.Decoder, b *strings.Builder, depth int) error {
	if depth > maxDepth {
		return errors.New("nested too deeply")
	}
	tok, err := dec.Token()
	if err != nil {
		return errors.New("not valid JSON")
	}
	switch t := tok.(type) {
	case nil:
		b.WriteString("null")
	case bool:
		fmt.Fprint(b, t)
	case json.Number:
		if strings.ContainsAny(t.String(), ".eE") || t.String() == "-0" {
			return fmt.Errorf("%s is not a plain integer", t)
		}
		b.WriteString(t.String())
	case string:
		if !cleanText(t) {
			return errors.New("text contains a broken character")
		}
		quote(b, t)
	case json.Delim:
		if t == '[' {
			b.WriteByte('[')
			for i := 0; dec.More(); i++ {
				if i > 0 {
					b.WriteByte(',')
				}
				if err := value(dec, b, depth+1); err != nil {
					return err
				}
			}
			b.WriteByte(']')
		} else {
			fields := map[string]string{}
			var names []string
			for dec.More() {
				tok, err := dec.Token()
				name, ok := tok.(string)
				if err != nil || !ok || !cleanText(name) {
					return errors.New("not valid JSON")
				}
				if _, seen := fields[name]; seen {
					return fmt.Errorf("%q appears twice", name)
				}
				var inner strings.Builder
				if err := value(dec, &inner, depth+1); err != nil {
					return err
				}
				fields[name] = inner.String()
				names = append(names, name)
			}
			sort.Strings(names)
			b.WriteByte('{')
			for i, name := range names {
				if i > 0 {
					b.WriteByte(',')
				}
				quote(b, name)
				b.WriteByte(':')
				b.WriteString(fields[name])
			}
			b.WriteByte('}')
		}
		if _, err := dec.Token(); err != nil {
			return errors.New("not valid JSON")
		}
	}
	return nil
}

// cleanText refuses U+FFFD: Go turns every unpaired surrogate into it, which would give different names one identity.
// It refuses NUL because PostgreSQL text cannot hold it.
func cleanText(s string) bool {
	return utf8.ValidString(s) && !strings.ContainsAny(s, "\uFFFD\x00")
}

func quote(b *strings.Builder, s string) {
	b.WriteByte('"')
	for _, r := range s {
		switch {
		case r == '"' || r == '\\':
			b.WriteByte('\\')
			b.WriteRune(r)
		case r == '\n':
			b.WriteString(`\n`)
		case r == '\r':
			b.WriteString(`\r`)
		case r == '\t':
			b.WriteString(`\t`)
		case r == '\b':
			b.WriteString(`\b`)
		case r == '\f':
			b.WriteString(`\f`)
		case r >= ' ' && r <= '~':
			b.WriteRune(r)
		case r > 0xFFFF:
			r -= 0x10000
			fmt.Fprintf(b, `\u%04x\u%04x`, 0xD800+(r>>10), 0xDC00+(r&0x3FF))
		default:
			fmt.Fprintf(b, `\u%04x`, r)
		}
	}
	b.WriteByte('"')
}
