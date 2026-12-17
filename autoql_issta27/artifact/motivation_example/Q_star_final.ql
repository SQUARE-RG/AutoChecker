/**
 * @name Zip Slip: unvalidated archive entry name used to build a file path
 * @description When the name of an archive entry is used verbatim to build the
 *              destination path of an extraction, a crafted entry name containing
 *              `..` segments or an absolute path can write files outside the
 *              intended extraction directory (Zip Slip).
 * @problem.severity error
 * @security-severity 8.8
 * @precision high
 * @tags security
 *       external/cwe/cwe-022
 * @kind path-problem
 * @id autoql/java/zip-slip-entry-name
 */

import java
import semmle.code.java.controlflow.Guards
import semmle.code.java.dataflow.DataFlow
import semmle.code.java.dataflow.TaintTracking
import semmle.code.java.security.PathSanitizer

/**
 * A call that reads the (attacker controlled) name of an archive entry.
 *
 * Modeled on the library contract (`ZipEntry.getName` and the equivalent
 * `ArchiveEntry.getName` of Apache Commons Compress) rather than on any
 * particular caller.
 */
private class ArchiveEntryNameCall extends MethodCall {
  ArchiveEntryNameCall() {
    this.getMethod().getName() = "getName" and
    exists(RefType entryType |
      entryType.hasQualifiedName("java.util.zip", "ZipEntry") or
      entryType.hasQualifiedName("org.apache.commons.compress.archivers", "ArchiveEntry")
    |
      this.getMethod().getDeclaringType().getAnAncestor() = entryType
    )
  }
}

/** The value of an archive entry name, which must be treated as untrusted. */
private class ArchiveEntryNameSource extends DataFlow::Node {
  ArchiveEntryNameSource() { this.asExpr() instanceof ArchiveEntryNameCall }
}

/** Types that represent a file / path being created, written or replaced. */
private predicate isPathWritingType(Type t) {
  exists(RefType r | r = t.getErasure().(RefType) |
    r.getAnAncestor() instanceof TypeFile
    or
    r.getAnAncestor().hasQualifiedName("java.io",
      ["FileOutputStream", "FileWriter", "RandomAccessFile", "FileReader", "PrintStream", "PrintWriter"])
    or
    r.getAnAncestor() instanceof TypePath
    or
    r.getAnAncestor().hasQualifiedName("java.nio.file", "Files")
    or
    r.getAnAncestor().hasQualifiedName("java.nio.channels", "FileChannel")
  )
}

/**
 * An argument of an API that creates, writes or reads a file at a given path.
 */
private class FilePathSink extends DataFlow::Node {
  FilePathSink() {
    // Writing to a file through java.io (e.g. `new FileOutputStream(destFile)`).
    exists(ClassInstanceExpr c, Expr arg |
      arg = this.asExpr() and
      arg = c.getArgument(0) and
      isPathWritingType(c.getConstructedType())
    )
    or
    // java.nio.file.Files / Path operations that create or write a path.
    exists(MethodCall mc, Expr arg, string name |
      arg = this.asExpr() and
      arg = mc.getAnArgument() and
      name = mc.getMethod().getName() and
      name = ["write", "copy", "move", "createFile", "createDirectory", "createDirectories",
              "newOutputStream", "newBufferedWriter", "newInputStream"] and
      isPathWritingType(mc.getMethod().getDeclaringType())
    )
    or
    // java.io.File file creation helpers.
    exists(MethodCall mc, Expr arg, string name |
      arg = this.asExpr() and
      arg = mc.getAnArgument() and
      name = mc.getMethod().getName() and
      name = ["renameTo", "createNewFile", "createTempFile"] and
      (
        isPathWritingType(mc.getMethod().getDeclaringType())
        or
        isPathWritingType(mc.getQualifier().getType())
      )
    )
  }
}

/** A call that computes a normalized / canonical form of a file or path. */
private predicate pathNormalization(Expr e) {
  e.(MethodCall).getMethod().getName() =
    ["normalize", "toRealPath", "toAbsolutePath", "getCanonicalPath", "getCanonicalFile",
     "getAbsolutePath", "getAbsoluteFile"]
}

/** A call that combines a trusted root with (possibly untrusted) path components. */
private predicate pathCreation(MethodCall mc) {
  (
    mc.getMethod().getName() = ["resolve", "resolveSibling", "of"] and
    mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypePath
  )
  or
  (
    mc.getMethod().getName() = "get" and
    mc.getMethod().getDeclaringType().hasQualifiedName("java.nio.file", "Paths")
  )
  or
  (
    mc.getMethod().getName() = "getPath" and
    mc.getMethod().getDeclaringType().getAnAncestor().hasQualifiedName("java.nio.file", "FileSystem")
  )
}

/**
 * One step of path construction / conversion: `mid` is used to build `next`.
 */
private predicate pathStep(Expr mid, Expr next) {
  // `new File(parent, child)`, `new FileOutputStream(file)`, ...
  exists(ClassInstanceExpr c |
    isPathWritingType(c.getConstructedType()) and
    mid = c.getAnArgument() and
    next = c
  )
  or
  // `root.resolve(name)`, `Paths.get(root, name)`, `Path.of(name)`, ...
  exists(MethodCall mc |
    pathCreation(mc) and
    mid = mc.getAnArgument() and
    next = mc
  )
  or
  // Conversions between `File`, `Path` and their string representations.
  exists(MethodCall mc |
    mid = mc.getQualifier() and
    mc.getMethod().getName() =
      ["toPath", "toFile", "toString", "getPath", "normalize", "toAbsolutePath", "toRealPath",
       "getCanonicalPath", "getAbsolutePath", "getCanonicalFile", "getAbsoluteFile"] and
    next = mc
  )
}

/** One local (intra-procedural) taint step between two expressions. */
private predicate localTaintStepExpr(Expr src, Expr dst) {
  DataFlow::localFlowStep(DataFlow::exprNode(src), DataFlow::exprNode(dst))
}

/** Holds if taint can flow locally from `src` to `dst` in zero or more steps. */
private predicate localTaint(Expr src, Expr dst) { localTaintStepExpr*(src, dst) }

/**
 * Holds if `to` is the value `orig` or is derived (locally) from the value
 * `orig` by building, normalizing or converting a path.
 */
private predicate derivesFrom(Expr orig, Expr to) {
  orig = to
  or
  localTaint(orig, to)
  or
  exists(Expr mid | derivesFrom(orig, mid) and pathStep(mid, to))
}

/** Holds if `arg` is a constant string denoting a traversal / absolute-path attempt. */
private predicate isTraversalArgument(Expr arg) {
  exists(string v | v = arg.(CompileTimeConstantExpr).getStringValue() | v.matches("%..%"))
}

/** Holds if the comparison counts its single argument (i.e. it is not an offset variant). */
private predicate hasSingleArgument(MethodCall mc) { not exists(Expr second | second = mc.getArgument(1)) }

/**
 * Holds if `checked` is a path that was normalized before `e`, so that a prefix
 * comparison on it is meaningful.
 */
private predicate isNormalizedPath(Expr checked) {
  pathNormalization(checked)
  or
  exists(Expr n | pathNormalization(n) and localTaint(n, checked))
}

/**
 * Holds if `g` evaluating to `b` implies that the value `checked` cannot be used
 * to escape the intended base directory:
 *  - `b = true`  : the branch on which `checked` is proven to be contained,
 *  - `b = false` : the branch on which a traversal attempt was excluded.
 */
private predicate pathSafetyCheck(Guard g, Expr checked, boolean b) {
  // Comparison with a trusted root through a contract API.
  exists(MethodCall mc |
    mc = g and
    checked = mc.getQualifier().getUnderlyingExpr() and
    hasSingleArgument(mc) and
    not isTraversalArgument(mc.getArgument(0)) and
    b = true
  |
    // `Path.startsWith` compares path components.
    mc.getMethod().getName() = "startsWith" and
    mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypePath
    or
    // String based prefix comparison, only meaningful on a normalized path.
    mc.getMethod().getName() = ["startsWith", "startsWithIgnoreCase"] and
    mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypeString and
    isNormalizedPath(checked)
    or
    // `File.equals(other)` / `Path.equals(other)` against a trusted root.
    mc.getMethod().getName() = ["equals", "equalsIgnoreCase"] and
    (
      mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypeFile
      or
      mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypePath
    )
  )
  or
  // Rejection of a traversal sequence in the value itself, e.g.
  // `if (name.contains("..") || name.startsWith("/")) throw ...;`
  exists(MethodCall mc |
    mc = g and
    checked = mc.getQualifier().getUnderlyingExpr() and
    hasSingleArgument(mc) and
    isTraversalArgument(mc.getArgument(0)) and
    mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypeString and
    mc.getMethod().getName() =
      ["contains", "indexOf", "startsWith", "endsWith", "equals", "equalsIgnoreCase",
       "startsWithIgnoreCase"] and
    b = false
  )
  or
  // Negated check: the safety property holds on the opposite branch.
  exists(LogNotExpr l | l = g |
    pathSafetyCheck(l.getExpr().(Guard), checked, b.booleanNot())
  )
  or
  // Conjunction: both sides hold on the true branch.
  exists(AndLogicalExpr a |
    a = g and
    b = true and
    (
      pathSafetyCheck(a.getLeftOperand().(Guard), checked, true)
      or
      pathSafetyCheck(a.getRightOperand().(Guard), checked, true)
    )
  )
  or
  // Disjunction: both sides fail on the false branch.
  exists(OrLogicalExpr o |
    o = g and
    b = false and
    (
      pathSafetyCheck(o.getLeftOperand().(Guard), checked, false)
      or
      pathSafetyCheck(o.getRightOperand().(Guard), checked, false)
    )
  )
}

/**
 * Holds if `c` calls a validation helper that throws whenever the path it is
 * given (derived from one of its parameters, possibly after normalization) is
 * not contained in a trusted root.
 */
private predicate validatingHelperCall(MethodCall c) {
  exists(Callable m, Guard g, Expr checked, boolean b, Parameter p, ThrowStmt t, Expr argExpr |
    m = c.getMethod().getSourceDeclaration() and
    exists(m.getBody()) and
    p = m.getAParameter() and
    g.getEnclosingCallable() = m and
    pathSafetyCheck(g, checked, b) and
    g.controls(t.getBasicBlock(), b.booleanNot()) and
    t.getEnclosingCallable() = m and
    (
      // The validated value is the parameter itself.
      checked = p.getAnAccess().getUnderlyingExpr()
      or
      // The validated value is built from the parameter (e.g. `param.normalize()`).
      exists(Expr n |
        pathNormalization(n) and
        derivesFrom(p.getAnAccess(), n) and
        localTaint(n, checked)
      )
      or
      // The validated value is built from the argument passed at the call site
      // (helpers that forward to another method).
      exists(int i |
        argExpr = c.getArgument(i) and
        derivesFrom(argExpr, checked)
      )
    )
  )
}

/**
 * Holds if a traversal check on a value derived from `source` is performed in a
 * branch-sensitive way strictly before `sink`, so that the sink cannot be reached
 * with an escaping path.
 */
private predicate validatedBeforeSink(DataFlow::Node source, DataFlow::Node sink) {
  exists(Guard g, Expr checked, boolean b, BasicBlock sinkBB |
    sinkBB = sink.asExpr().getBasicBlock() and
    pathSafetyCheck(g, checked, b) and
    g.controls(sinkBB, b) and
    derivesFrom(source.asExpr(), checked)
  )
  or
  // Validation performed by the caller right before invoking the method that
  // contains the sink (e.g. `if (!within(root, p)) throw ...; extract(p);`).
  exists(Guard g, Expr checked, boolean b, Callable sinkMethod, MethodCall call |
    sinkMethod = sink.getEnclosingCallable() and
    call.getEnclosingCallable() = g.getEnclosingCallable() and
    (call.getMethod() = sinkMethod or call.getMethod().overrides*(sinkMethod)) and
    pathSafetyCheck(g, checked, b) and
    g.controls(call.getBasicBlock(), b) and
    derivesFrom(source.asExpr(), checked)
  )
}

module ZipSlipConfig implements DataFlow::ConfigSig {
  predicate isSource(DataFlow::Node source) { source instanceof ArchiveEntryNameSource }

  predicate isSink(DataFlow::Node sink) { sink instanceof FilePathSink }

  predicate isBarrier(DataFlow::Node sanitizer) {
    sanitizer instanceof PathInjectionSanitizer
    or
    // A call into a helper that rejects escaping paths for us.
    exists(MethodCall c | c = sanitizer.asExpr() and validatingHelperCall(c))
  }

  predicate isAdditionalFlowStep(DataFlow::Node n1, DataFlow::Node n2) {
    pathStep(n1.asExpr(), n2.asExpr())
  }
}

module ZipSlipFlow = TaintTracking::Global<ZipSlipConfig>;

import ZipSlipFlow::PathGraph

from ZipSlipFlow::PathNode source, ZipSlipFlow::PathNode sink
where
  ZipSlipFlow::flowPath(source, sink) and
  not validatedBeforeSink(source.getNode(), sink.getNode())
select sink.getNode(), source, sink,
  "Archive entry name is used to build the destination path without verifying that the " +
    "result stays inside the extraction directory; a crafted entry name (e.g. '../../evil') " +
    "can write files outside of it."
