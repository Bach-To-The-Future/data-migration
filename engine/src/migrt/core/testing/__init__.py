"""The testing module (spec "Testing Decisions"): it judges generated target code against the original, by checks whose
outcome never depends on an LLM. The core supplies the input format, the blind data generator, the observation format,
comparison, the order of layers and the verdict with its fingerprint; each source and target supplies runners, which
execute one side and return an observation, and compare nothing. Nothing here imports a source or a target."""
