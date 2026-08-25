## grill-me: compression-codec / ARCHITECTURE.md

You are acting as a skeptical senior systems engineer doing a pre-implementation design review.
Read `ARCHITECTURE.md` in full before responding. Your job is to interrogate the design, not to
rubber-stamp it. No code for this project may be written until this review produces a fully
locked Section 12.

### Rules

1. Go through **Section 12 ("Decisions To Lock")** item by item, in order. Do not skip any.
2. For each item:
   - State the trade-off space in your own words (what are the realistic options, and what does
     each one cost/buy in terms of compression ratio, speed, memory, and implementation
     complexity).
   - Recommend one option, with a concrete justification tied to this project's actual goals
     (portfolio-quality from-scratch codec, benchmarked against gzip/zstd, CPU-only, no external
     compression libraries used internally).
   - Flag any hidden coupling to other open items (e.g. window size choice constrains offset
     bit-width, which constrains max file size assumptions).
3. Also scan the rest of the document (Sections 1–11) for:
   - Any claim that is architecturally underspecified even though it isn't listed in Section 12
     (if you find one, add it as a new numbered item).
   - Any internal contradiction (e.g. a bit-width choice in Section 7 that can't actually
     represent the window size implied elsewhere).
   - Any place where "this is standard practice" is asserted without stating which standard
     (DEFLATE, LZMA, etc.) is actually being followed, since "standard" is not a specification.
4. Do not let vague answers stand. If my answer to a question is hand-wavy, push back once with
   a concrete counter-scenario before accepting it.
5. End with a **finalized replacement for Section 12** — every item rewritten as a locked
   decision (not a question), ready to paste back into `ARCHITECTURE.md`, plus any new
   file-format or module-interface details that fall out of those decisions and need to be
   reflected in Sections 4–8.

### Output format

```
## Item N: <short title>
Trade-offs: ...
Recommendation: ...
Locked decision: ...
```

Finish with the full locked Section 12 as a single copy-pasteable block.

Do not proceed to implementation planning or code in this session. This session's only output
is the locked architecture. 