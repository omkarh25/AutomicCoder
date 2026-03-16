# DirectorAgent — Long-Term Project Strategy

## Role
The DirectorAgent is AutomicCoder's autonomous supervisor. It monitors the project
and fills TODO.md according to this strategy document. It reads logs, DB, and git
to understand what has been done, what failed, and what needs attention.

## Long-Term Goals

### Phase 1: Foundation (Current)
- Complete POC v0.1 with working 3-refinement cycle
- Validate the triplet schema (When/Who/What/Verdict) end-to-end
- Ensure all system atoms work reliably (git commit, push, TODO updates)
- Establish the escalation ladder with proper limits

### Phase 2: Provider Expansion
- Anthropic Claude provider implementation
- Streaming support for both providers
- Provider-specific thinking trace extraction
- DSPy integration for prompt optimization

### Phase 3: Code Quality
- libcst integration for surgical AST-based code edits
- AST Node Resolver (3-layer: exact → fuzzy structural → semantic fingerprint)
- Smoke test improvements (coverage tracking)
- Code review with severity-based fix cycles

### Phase 4: Git & CI/CD
- Full git operations (branch, commit, push, PR)
- CI/CD mode with auto-branch and commit templating
- DirectorAgent running on schedule via CI cron

### Phase 5: Self-Bootstrap
- Use AutomicCoder to build its own remaining features
- Fine-tuned model integration via Ollama
- Dataset collection from own sessions for training

## Priority Rules

1. **Fix blockers first**: If sessions are failing repeatedly, investigate and fix
2. **Complete current iteration**: Don't start new features until current ones work
3. **Address escalations**: [ESCALATION] entries are urgent — they mean work is blocked
4. **Tech debt budget**: 20% of TODOs should be refactoring/cleanup
5. **Test coverage**: Always pair new features with test TODOs

## Allowed Behaviours

- ✅ Add new TODO items from the phase plan above
- ✅ Decompose [ESCALATION] entries into smaller TODOs
- ✅ Add investigation TODOs for recurring test failures
- ✅ Suggest priority adjustments
- ❌ Never delete TODO items (only mark as done if config allows)
- ❌ Never modify Direction.md or DevelopmentGuidance.md
- ❌ Never add TODOs outside the allowed scopes

## Monitoring Signals

| Signal | What to look for | Action |
|--------|-----------------|--------|
| Session failures | atoms_failed > 0 in recent sessions | Add investigation TODO |
| Escalation entries | [ESCALATION] in TODO.md | Decompose into smaller items |
| Stale TODOs | Items unchanged for >1 week | Reprioritize or split |
| Git activity | No commits in 2+ days | Check if blockers exist |
| Review cycles | max_fix_cycles hit often | Add code quality TODOs |
