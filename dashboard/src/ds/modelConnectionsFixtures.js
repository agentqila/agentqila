// Fixtures of the Model connections tests: the shapes of GET /api/models/schema and /api/models/bindings (Rust, cc-models).
export const SCHEMA = {
  providers: [
    { id: 'ollama', label: 'Ollama', default_endpoint: 'http://localhost:11434', credential: 'none', credential_example: '', default_data_class: 'local', hosted: false, extra_fields: [], discovery: 'ollama_tags', door: 'local_slm', allowed_data_classes: ['local', 'self_hosted', 'third_party'], note: 'Small models on this machine.' },
    { id: 'anthropic', label: 'Anthropic', default_endpoint: 'https://api.anthropic.com', credential: 'required', credential_example: 'env:ANTHROPIC_API_KEY', default_data_class: 'third_party', hosted: true, extra_fields: [], discovery: 'none', door: 'hosted_api', allowed_data_classes: ['third_party'] },
    { id: 'bedrock', label: 'AWS Bedrock', default_endpoint: '', credential: 'required', credential_example: 'env:AWS_PROFILE', default_data_class: 'third_party', hosted: true, extra_fields: ['region'], discovery: 'none', door: 'hosted_api', allowed_data_classes: ['third_party'] },
    { id: 'vllm', label: 'vLLM', default_endpoint: 'http://localhost:8000', credential: 'optional', credential_example: 'env:VLLM_API_KEY', default_data_class: 'self_hosted', hosted: false, extra_fields: [], discovery: 'openai_models', door: 'own_endpoint', allowed_data_classes: ['local', 'self_hosted', 'third_party'] },
  ],
  doors: [
    { id: 'local_slm', label: 'Local small model (Ollama)', providers: ['ollama'], note: 'Free and private.' },
    { id: 'hosted_api', label: 'Hosted API (bring your key)', providers: ['anthropic', 'bedrock'], note: 'You supply a reference to your key.' },
    { id: 'own_endpoint', label: 'My own endpoint (OpenAI-compatible)', providers: ['vllm'], note: 'A server you run.' },
  ],
  data_classes: ['local', 'self_hosted', 'third_party'], data_class_help: { local: 'Runs on this machine.', self_hosted: 'Runs in your network.', third_party: 'Run by someone else.' },
  content_allowed: ['none', 'redacted', 'full'], content_allowed_help: { none: 'No content.', redacted: 'Secrets removed.', full: 'As it is.' },
  handling: ['metadata_only', 'redacted', 'full'], handling_help: { metadata_only: 'Counts and ids only.', redacted: 'Text with secrets removed.', full: 'The text as it is.' },
  roles: [
    { id: 'upstream', label: 'Upstream', summary: "The agent's own model traffic.", fail_mode: 'error', default_off: false },
    { id: 'judge', label: 'Judge', summary: 'Scores sessions.', fail_mode: 'skip', default_off: false },
    { id: 'compressor', label: 'Compressor', summary: 'Summarises content.', fail_mode: 'deterministic', default_off: true },
    { id: 'classifier', label: 'Classifier', summary: 'Tells what kind of content a block is.', fail_mode: 'deterministic', default_off: false },
    { id: 'router', label: 'Router', summary: 'Chooses a model per request.', fail_mode: 'deterministic', default_off: true },
    { id: 'embedder', label: 'Embedder', summary: 'Vectors.', fail_mode: 'deterministic', default_off: true },
  ],
  can_write: true,
}
export const BINDINGS = {
  in_force: [
    { role: 'judge', connection_id: 'settings:judge', model: 'claude-sonnet-5-5', handling: 'redacted', active: true, fallback: null, source: { kind: 'env', set: [{ name: 'CC_EVAL_JUDGE_MODEL' }, { name: 'CC_EVAL_JUDGE_PROVIDER' }] }, guard: { allow: false, reason: 'A third party model gets no content unless the connection allows it.' } },
    { role: 'classifier', connection_id: 'settings:clarity', model: 'qwen2.5:3b', handling: 'full', active: true, fallback: { model: 'qwen2.5:1.5b', connection_id: 'x' }, source: { kind: 'default', set: [] }, guard: { allow: true } },
    { role: 'upstream', connection_id: 'settings:upstream', model: '', model_note: 'The client chooses the model per request.', handling: 'full', active: true, source: { kind: 'env', set: [{ name: 'CC_UPSTREAM' }] }, guard: { allow: true } },
  ],
  in_force_connections: [
    { connection_id: 'settings:judge', name: 'Judge (from settings)', data_class: 'third_party' },
    { connection_id: 'settings:clarity', name: 'Clarity model (from settings)', data_class: 'local' },
    { connection_id: 'settings:upstream', name: 'Upstream (from settings)', data_class: 'third_party' },
  ],
  bindings: [{ binding_id: 'mb_1', role: 'compressor', connection_id: 'mc_1', model: 'qwen2.5:3b', enabled: true }],
}
