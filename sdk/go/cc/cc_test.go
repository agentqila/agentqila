package cc

import (
	"testing"
)

func TestCompress(t *testing.T) {
	input := "The implementation requires configuration and authentication for the development environment."
	result := Compress(input)
	expected := "The impl requires config and auth for the dev env."
	if result != expected {
		t.Errorf("Compress() = %q, want %q", result, expected)
	}
}

func TestDecompress(t *testing.T) {
	input := "The impl requires config and auth for the dev env."
	result := Decompress(input)
	expected := "The implementation requires configuration and authentication for the development environment."
	if result != expected {
		t.Errorf("Decompress() = %q, want %q", result, expected)
	}
}

func TestEstimateTokens(t *testing.T) {
	tokens := EstimateTokens("Hello world this is a test")
	if tokens < 5 || tokens > 10 {
		t.Errorf("EstimateTokens() = %d, expected 5-10", tokens)
	}
}

func TestInterceptor(t *testing.T) {
	ic := NewInterceptor(Options{Level: "O2", Shorthand: true})
	result := ic.Intercept("The implementation requires configuration", "tool", "test")

	if result.SavingsPct <= 0 {
		t.Errorf("Expected savings > 0, got %d%%", result.SavingsPct)
	}

	stats := ic.Stats()
	if stats.Calls != 1 {
		t.Errorf("Expected 1 call, got %d", stats.Calls)
	}
}

func BenchmarkCompress(b *testing.B) {
	text := "The implementation requires configuration and authentication for the development environment."
	for i := 0; i < b.N; i++ {
		Compress(text)
	}
}
