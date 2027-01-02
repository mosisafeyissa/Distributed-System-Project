// Package deadline shares one request budget across ForwardAuth, retries and upstream calls.
package deadline

import (
	"context"
	"crypto/rand"
	"encoding/json"
	"fmt"
	"net/http"
	"time"
)

type Config struct {
	Milliseconds int `json:"milliseconds"`
}

func CreateConfig() *Config {
	return &Config{Milliseconds: 800}
}

type middleware struct {
	next    http.Handler
	timeout time.Duration
}

func New(_ context.Context, next http.Handler, config *Config, _ string) (http.Handler, error) {
	if config.Milliseconds <= 0 {
		return nil, fmt.Errorf("deadline must be positive")
	}
	return &middleware{next: next, timeout: time.Duration(config.Milliseconds) * time.Millisecond}, nil
}

const correlation = "X-Correlation-Id"

func requestID(r *http.Request) string {
	values := r.Header.Values(correlation)
	if len(values) == 1 && len(values[0]) > 0 && len(values[0]) <= 128 {
		valid := true
		for _, c := range values[0] {
			if c < 33 || c > 126 {
				valid = false
			}
		}
		if valid {
			return values[0]
		}
	}
	var random [16]byte
	rand.Read(random[:])
	random[6] = random[6]&0x0f | 0x40
	random[8] = random[8]&0x3f | 0x80
	return fmt.Sprintf("%x-%x-%x-%x-%x", random[:4], random[4:6], random[6:8], random[8:10], random[10:])
}

func (m *middleware) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	id := requestID(r)
	r.Header.Set(correlation, id)
	ctx, cancel := context.WithTimeout(r.Context(), m.timeout)
	defer cancel()
	response := &writer{ResponseWriter: w, ctx: ctx, id: id}
	m.next.ServeHTTP(response, r.WithContext(ctx))
	if !response.started && ctx.Err() == context.DeadlineExceeded {
		response.WriteHeader(http.StatusGatewayTimeout)
	}
}

// Replace the cancellation response only before headers are committed.
type writer struct {
	http.ResponseWriter
	ctx     context.Context
	id      string
	started bool
	expired bool
}

func (w *writer) WriteHeader(status int) {
	if w.started {
		return
	}
	w.started = true
	w.Header().Set(correlation, w.id)
	if w.ctx.Err() != context.DeadlineExceeded {
		w.ResponseWriter.WriteHeader(status)
		return
	}
	w.expired = true
	w.Header().Del("Content-Length")
	w.Header().Del("Content-Encoding")
	w.Header().Set("Content-Type", "application/json")
	w.ResponseWriter.WriteHeader(http.StatusGatewayTimeout)
	json.NewEncoder(w.ResponseWriter).Encode(map[string]any{
		"status": 504, "error": "GATEWAY_TIMEOUT", "message": "Gateway deadline exceeded",
		"correlationId": w.id, "timestamp": time.Now().UTC().Format(time.RFC3339Nano),
	})
}

func (w *writer) Write(data []byte) (int, error) {
	if !w.started {
		w.WriteHeader(http.StatusOK)
	}
	if w.expired {
		return len(data), nil
	}
	return w.ResponseWriter.Write(data)
}
