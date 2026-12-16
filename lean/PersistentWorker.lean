import Lean

open Lean Elab

abbrev ImportKey := Bool × Array Import
abbrev ImportCache := Array (ImportKey × Environment)

-- Each cached Mathlib environment costs on the order of a GB per worker process; keep few.
def maxCacheEntries : Nat := 2

def findCached? (cache : ImportCache) (key : ImportKey) : Option (Environment × ImportCache) := do
  let idx ← cache.findIdx? (fun entry => entry.1 == key)
  let entry ← cache[idx]?
  let rest := cache.eraseIdxIfInBounds idx
  let next := #[entry] ++ rest
  return (entry.2, next)

def insertCache (cache : ImportCache) (key : ImportKey) (env : Environment) : ImportCache :=
  let next := #[(key, env)] ++ cache.filter (fun entry => entry.1 != key)
  if next.size > maxCacheEntries then next.extract 0 maxCacheEntries else next

/-- Write `env` as `fname` (an .olean), as `lean -o` does after elaborating; errors are returned. -/
def writeOlean (env : Environment) (opts : Options) (fname : System.FilePath) : IO (Option String) := do
  try
    if let some dir := fname.parent then IO.FS.createDirAll dir
    writeModule (writeIR := !Compiler.compiler.postponeCompile.get opts) env fname
    return none
  catch e =>
    return some (toString e)

/-- Check `text` as module `modName`; with `olean?`, also write its .olean when it has no errors
(saves a second, from-scratch `lean -o` run that re-imports everything and re-elaborates the file). -/
unsafe def checkSource (modName text : String) (cache : ImportCache)
    (olean? : Option System.FilePath := none) : IO (Json × ImportCache) := do
  let name := modName.toName
  let ctx := Parser.mkInputContext text (modName ++ ".lean")
  let (header, parserState, messages) ← Parser.parseHeader ctx
  let hbStart ← IO.getNumHeartbeats
  let mut cacheHit := false
  let (messages, cache, final?) ← if messages.hasErrors then pure (messages, cache, none) else do
    let key : ImportKey := (HeaderSyntax.isModule header, HeaderSyntax.imports header)
    let (env, messages, cache) ← match findCached? cache key with
      | some (env, nextCache) =>
        cacheHit := true
        let messages := checkModuleNamePortability name ctx (HeaderSyntax.startPos header) messages
        pure (env.setMainModule name, messages, nextCache)
      | none =>
        -- Lean clears this flag once an import has run, so a second, different header would fail with
        -- "`enableInitializersExecution` must be run before calling `importModules`": set it every time.
        enableInitializersExecution
        let (env, messages) ← processHeader header {} messages ctx (mainModule := name)
        let nextCache := if messages.hasErrors then cache else insertCache cache key env
        pure (env, messages, nextCache)
    if messages.hasErrors then pure (messages, cache, none) else do
      -- `IO.processCommands` (what `lean` itself uses) collects the messages of every command
      -- snapshot, including errors from declarations elaborated in background tasks. The bare
      -- `Frontend.processCommands` loop does not, and reported every file as error-free.
      let st ← IO.processCommands ctx parserState (Command.mkState env messages {})
      let cmdState := st.commandState
      pure (messages ++ cmdState.messages, cache, some (cmdState.env, cmdState.scopes[0]!.opts))
  let hbEnd ← IO.getNumHeartbeats
  let heartbeats := hbEnd - hbStart
  let mut errors : Array String := #[]
  for msg in messages.toArray do
    if msg.severity == .error then
      errors := errors.push s!"{msg.pos.line}:{msg.pos.column}: {← msg.data.toString}"
  let status : String := if errors.isEmpty then "ok" else "error"
  let mut fields : List (String × Json) := [
    ("module", toJson modName),
    ("status", toJson status),
    ("errors", toJson errors),
    ("cache_hit", toJson cacheHit),
    ("heartbeats", toJson heartbeats)
  ]
  if let some fname := olean? then
    match final?, errors.isEmpty with
    | some (env, opts), true =>
      match ← writeOlean env opts fname with
      | none => fields := fields ++ [("olean_written", toJson true)]
      | some err => fields := fields ++ [("olean_written", toJson false), ("olean_error", toJson err)]
    | _, _ => fields := fields ++ [("olean_written", toJson false)]
  return (Json.mkObj fields, cache)

def getStrField (j : Json) (k : String) : Option String :=
  match j.getObjValAs? String k with
  | .ok v => some v
  | .error _ => none

def getBoolField (j : Json) (k : String) : Bool :=
  match j.getObjValAs? Bool k with
  | .ok v => v
  | .error _ => false

unsafe def main (_args : List String) : IO Unit := do
  initSearchPath (← findSysroot)
  enableInitializersExecution
  let stdin ← IO.getStdin
  let stdout ← IO.getStdout
  let mut cache : ImportCache := #[]
  while true do
    let line ← stdin.getLine
    if line.isEmpty then
      break
    let trimmed := line.trim
    if trimmed.isEmpty then
      continue
    match Json.parse trimmed with
    | .error err =>
      let resp := Json.mkObj [
        ("status", toJson "error"),
        ("errors", toJson #[s!"worker json parse error: {err}"]),
        ("cache_hit", toJson false)
      ]
      stdout.putStrLn resp.compress
      stdout.flush
    | .ok req =>
      if getBoolField req "reset_cache" then
        cache := #[]
      let modName := (getStrField req "module").getD "Main"
      let text ← match getStrField req "text" with
        | some t => pure t
        | none =>
          match getStrField req "file" with
          | some p => IO.FS.readFile p
          | none => pure ""
      let olean? := (getStrField req "olean").map System.FilePath.mk
      let (resp, nextCache) ← checkSource modName text cache olean?
      cache := nextCache
      -- echo the request id so the client can match responses to requests
      let resp := match req.getObjVal? "id" with
        | .ok v => resp.setObjVal! "id" v
        | .error _ => resp
      stdout.putStrLn resp.compress
      stdout.flush
