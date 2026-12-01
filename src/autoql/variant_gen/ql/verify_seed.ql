import java

private string bodyStatus(Callable c) {
  not exists(c.getBody()) and result = "no_body"
  or
  exists(BlockStmt b | b = c.getBody() |
    if b.getNumStmt() = 0
    then result = "empty"
    else
      if
        b.getNumStmt() = 1 and
        exists(ReturnStmt r | r = b.getStmt(0) |
          not exists(r.getResult()) or r.getResult() instanceof NullLiteral
        )
      then result = "null_or_empty_return"
      else result = "non_trivial"
  )
}

from Callable c, RefType decl, int startLine, int endLine
where
  c.fromSource() and
  decl = c.getDeclaringType() and
  startLine = c.getLocation().getStartLine() and
  (
    endLine = c.getBody().getLocation().getEndLine()
    or
    not exists(c.getBody()) and endLine = c.getLocation().getEndLine()
  )
select
  c.getFile().getRelativePath() as file,
  decl.getName() as class_name,
  c.getName() as method,
  c.getSignature() as signature,
  startLine as start_line,
  endLine as end_line,
  bodyStatus(c) as body_status
