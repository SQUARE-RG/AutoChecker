import java

from Call c, Callable caller, Callable callee
where
  caller = c.getEnclosingCallable() and
  callee = c.getCallee() and
  caller.fromSource() and
  callee.fromSource() and
  caller != callee and
  not callee instanceof Constructor
select
  caller.getDeclaringType().getName() as caller_class,
  caller.getName() as caller_method,
  callee.getDeclaringType().getName() as callee_class,
  callee.getName() as callee_method
