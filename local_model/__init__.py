"""Optional local-model workspace: LM Studio text + Kokoro ONNX voice, no cloud APIs.

Two entrypoints live here and deliberately share one engine:

main.py -> standalone offline bot (its own token, its own process)
plugin.py -> optional commands added to the main bot

Nothing in this package is imported unless config.ENABLE_LOCAL_MODEL_PLUGIN is true
and the main bot calls register_local_model_features(). Kokoro dependencies are
imported lazily, so a machine without them can still use the text path.
"""