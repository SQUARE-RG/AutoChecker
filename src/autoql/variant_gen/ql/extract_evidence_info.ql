import java

/* __EVIDENCE_PREDICATE_PLACEHOLDER__ */

from string kind, string c1, string c2, string c3, string c4, string c5
where
  (
    kind = "enclosing_callable" and
    exists(Callable c, RefType decl |
      c.fromSource() and
      decl = c.getDeclaringType() and
      callableOverlapsEvidence(c) and
      c1 = c.getFile().getRelativePath() and
      c2 = decl.getPackage().getName() and
      c3 = decl.getName() and
      c4 = c.getSignature() and
      c5 = concat(RefType sup | sup = decl.getASourceSupertype() and not sup.hasQualifiedName("java.lang", "Object") | sup.getQualifiedName(), ";")
    )
  )
  or
  (
    kind = "call" and
    exists(Call call, Callable callee, RefType decl |
      call.getFile().getRelativePath() = c1 and
      exprInEvidence(call) and
      callee = call.getCallee() and
      decl = callee.getDeclaringType() and
      c2 = decl.getPackage().getName() and
      c3 = decl.getName() and
      c4 = callee.getName() and
      c5 = call.getNumArgument().toString()
    )
  )
  or
  (
    kind = "call_edge" and
    exists(Call call, Callable caller, Callable callee |
      caller = call.getEnclosingCallable() and
      callee = call.getCallee() and
      caller.fromSource() and
      callee.fromSource() and
      callableOverlapsEvidence(caller) and
      callableOverlapsEvidence(callee) and
      caller != callee and
      c1 = caller.getDeclaringType().getQualifiedName() and
      c2 = caller.getSignature() and
      c3 = callee.getDeclaringType().getQualifiedName() and
      c4 = callee.getSignature() and
      c5 = ""
    )
  )
  or
  (
    kind = "override" and
    exists(Method m, Method sup |
      m.fromSource() and
      callableOverlapsEvidence(m) and
      m.overrides(sup) and
      not sup.getDeclaringType().hasQualifiedName("java.lang", "Object") and
      c1 = m.getDeclaringType().getQualifiedName() and
      c2 = m.getSignature() and
      c3 = sup.getDeclaringType().getQualifiedName() and
      c4 = sup.getSignature() and
      c5 = ""
    )
  )
  or
  (
    kind = "annotation" and
    exists(Callable c, Annotation a |
      c.fromSource() and
      callableOverlapsEvidence(c) and
      c1 = c.getFile().getRelativePath() and
      (
        a = c.getAnAnnotation() and c2 = "callable" and c3 = c.getDeclaringType().getName() + "." + c.getSignature()
        or
        a = c.getDeclaringType().getAnAnnotation() and c2 = "type" and c3 = c.getDeclaringType().getName()
        or
        exists(Parameter p | p = c.getAParameter() and a = p.getAnAnnotation() and c2 = "parameter" and c3 = c.getDeclaringType().getName() + "." + c.getSignature() + ":" + p.getName())
      ) and
      c4 = a.getType().getQualifiedName() and
      c5 = ""
    )
  )
  or
  (
    kind = "external_type" and
    exists(Callable c, RefType t |
      c.fromSource() and
      callableOverlapsEvidence(c) and
      c1 = c.getFile().getRelativePath() and
      (
        exists(Expr e | e.getEnclosingCallable() = c and t = e.getType().(RefType).getSourceDeclaration())
        or
        t = c.getReturnType().(RefType).getSourceDeclaration()
        or
        t = c.getAParameter().getType().(RefType).getSourceDeclaration()
        or
        t = c.getDeclaringType().getASourceSupertype+().getSourceDeclaration()
        or
        t = c.getAnAnnotation().getType().getSourceDeclaration()
        or
        t = c.getDeclaringType().getAnAnnotation().getType().getSourceDeclaration()
        or
        t = c.getAParameter().getAnAnnotation().getType().getSourceDeclaration()
        or
        exists(Field f | f.getDeclaringType() = c.getDeclaringType() and exists(FieldAccess fa | fa.getEnclosingCallable() = c and fa.getField() = f) and t = f.getType().(RefType).getSourceDeclaration())
      ) and
      not t.getPackage().getName().matches("java.%") and
      not t.getPackage().getName() = "java" and
      t.getPackage().getName() != "" and
      c2 = t.getPackage().getName() and
      c3 = t.getName() and
      c4 = t.getQualifiedName() and
      c5 = ""
    )
  )
select kind, c1, c2, c3, c4, c5
