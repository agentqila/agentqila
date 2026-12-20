use cc_embed::runtime::compress_family;
use cc_shape::Family::*;

#[test]
fn compress_family_table() {
    let g = "/v1beta/models/gemini-2.5-pro";
    let rows: Vec<(String, Option<cc_shape::Family>)> = vec![
        ("/v1/messages".into(), Some(Anthropic)),
        ("/v1/messages/count_tokens".into(), None),
        ("/v1/chat/completions".into(), Some(OpenaiChat)),
        ("/openai/v1/chat/completions".into(), Some(OpenaiChat)),
        ("/v1/responses".into(), Some(OpenaiResponses)),
        ("/v1/responses/resp_1".into(), None),
        ("/v1/responses/input_tokens".into(), None),
        ("/v2/chat".into(), Some(CohereChat)),
        ("/model/anthropic.claude-x/converse".into(), Some(BedrockConverse)),
        ("/model/m/converse-stream".into(), Some(BedrockConverse)),
        ("/model/m/invoke".into(), None),
        (format!("{g}:generateContent"), Some(Gemini)),
        (format!("{g}:streamGenerateContent?alt=sse"), Some(Gemini)),
        (format!("{g}:countTokens"), None),
        ("/v1/projects/p/locations/l/publishers/google/models/g:generateContent".into(), Some(Gemini)),
        ("/v2/chat/".into(), Some(CohereChat)),
        ("/v1/messages/".into(), Some(Anthropic)),
        (format!("{g}:generateContent/"), Some(Gemini)),
        (format!("{g}:generateContent?alt=sse"), Some(Gemini)),
        (format!("{g}:streamGenerateContent/?alt=sse"), Some(Gemini)),
        ("/".into(), None),
    ];
    for (path, want) in rows {
        assert_eq!(compress_family(&path), want, "{path}");
    }
}
