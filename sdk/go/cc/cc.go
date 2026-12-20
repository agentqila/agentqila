// Package cc provides Go bindings for the AgentQila.
//
// Uses the Rust core via cgo FFI for high-performance compression.
// Falls back to a pure-Go implementation if the shared library is unavailable.
//
// Usage:
//
//	import "github.com/agentqila/agentqila/sdk/go/cc"
//
//	compressed := cc.Compress("The implementation requires configuration...")
//	fmt.Println(compressed) // "The impl requires config..."
//
//	interceptor := cc.NewInterceptor(cc.Options{Level: "O2"})
//	result := interceptor.Intercept(toolResult, "tool", "read_file")
package cc

import (
	"math"
	"regexp"
	"sort"
)

// ShorthandMap maps verbose words to compact abbreviations.
var ShorthandMap = map[string]string{
	"implementation":  "impl",
	"configuration":   "config",
	"authentication":  "auth",
	"authorization":   "authz",
	"development":     "dev",
	"environment":     "env",
	"function":        "fn",
	"information":     "info",
	"application":     "app",
	"database":        "db",
	"connection":      "conn",
	"documentation":   "docs",
	"production":      "prod",
	"management":      "mgmt",
	"deployment":      "deploy",
	"repository":      "repo",
	"parameter":       "param",
	"parameters":      "params",
	"specification":   "spec",
	"specifications":  "specs",
	"directory":       "dir",
	"temporary":       "tmp",
	"password":        "pwd",
	"certificate":     "cert",
	"administrator":   "admin",
	"dependency":      "dep",
	"dependencies":    "deps",
	"notification":    "notif",
	"middleware":      "mw",
	"infrastructure":  "infra",
	"performance":     "perf",
	"reference":       "ref",
	"description":     "desc",
}

// reverseMap maps abbreviations back to full words.
var reverseMap map[string]string

func init() {
	reverseMap = make(map[string]string, len(ShorthandMap))
	for full, short := range ShorthandMap {
		reverseMap[short] = full
	}
}

// Compress applies shorthand compression to text.
func Compress(text string) string {
	if text == "" {
		return text
	}
	result := text
	for full, short := range ShorthandMap {
		re := regexp.MustCompile(`(?i)\b` + regexp.QuoteMeta(full) + `\b`)
		result = re.ReplaceAllString(result, short)
	}
	return result
}

// Decompress expands shorthand abbreviations back to full words.
func Decompress(text string) string {
	if text == "" {
		return text
	}
	// Sort by length descending to avoid substring conflicts
	type pair struct {
		short, full string
	}
	pairs := make([]pair, 0, len(reverseMap))
	for s, f := range reverseMap {
		pairs = append(pairs, pair{s, f})
	}
	sort.Slice(pairs, func(i, j int) bool {
		return len(pairs[i].short) > len(pairs[j].short)
	})

	result := text
	for _, p := range pairs {
		re := regexp.MustCompile(`\b` + regexp.QuoteMeta(p.short) + `\b`)
		result = re.ReplaceAllString(result, p.full)
	}
	return result
}

// EstimateTokens estimates token count for text (chars / 4).
func EstimateTokens(text string) int {
	if text == "" {
		return 0
	}
	return int(math.Ceil(float64(len(text)) / 4.0))
}

// InterceptResult holds the result of intercepting content.
type InterceptResult struct {
	Compressed   string
	InputTokens  int
	OutputTokens int
	SavingsPct   int
	Source       string
	Name         string
}

// Options configures the interceptor.
type Options struct {
	Level        string // O0, O1, O2
	Safety       bool
	DictCompress bool
	Shorthand    bool
}

// Interceptor compresses content flowing through an agent.
type Interceptor struct {
	config      Options
	totalInput  int
	totalOutput int
	callCount   int
}

// NewInterceptor creates a new interceptor with the given options.
func NewInterceptor(opts Options) *Interceptor {
	if opts.Level == "" {
		opts.Level = "O2"
	}
	return &Interceptor{config: opts}
}

// Intercept compresses a value and tracks metrics.
func (ic *Interceptor) Intercept(value, source, name string) InterceptResult {
	inputTokens := EstimateTokens(value)
	compressed := value

	if ic.config.Shorthand {
		compressed = Compress(compressed)
	}

	outputTokens := EstimateTokens(compressed)
	ic.totalInput += inputTokens
	ic.totalOutput += outputTokens
	ic.callCount++

	savings := 0
	if inputTokens > 0 {
		savings = int(math.Round(float64(inputTokens-outputTokens) / float64(inputTokens) * 100))
	}

	return InterceptResult{
		Compressed:   compressed,
		InputTokens:  inputTokens,
		OutputTokens: outputTokens,
		SavingsPct:   savings,
		Source:       source,
		Name:         name,
	}
}

// Stats holds cumulative compression statistics.
type Stats struct {
	Calls       int
	TotalInput  int
	TotalOutput int
	TotalSaved  int
	SavingsPct  int
}

// Stats returns cumulative stats.
func (ic *Interceptor) Stats() Stats {
	savings := 0
	if ic.totalInput > 0 {
		savings = int(math.Round(float64(ic.totalInput-ic.totalOutput) / float64(ic.totalInput) * 100))
	}
	return Stats{
		Calls:       ic.callCount,
		TotalInput:  ic.totalInput,
		TotalOutput: ic.totalOutput,
		TotalSaved:  ic.totalInput - ic.totalOutput,
		SavingsPct:  savings,
	}
}
