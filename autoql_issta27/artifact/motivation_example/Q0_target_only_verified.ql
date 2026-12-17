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
    r.getAnAncestor().hasQualifiedName("java.nio.file", "Path")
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
    exists(ConstructorCall c, Expr arg |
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
      (
        name = ["write", "copy", "move", "createFile", "createDirectory", "createDirectories",
                 "newOutputStream", "newBufferedWriter", "newInputStream"]
        or
        name = ["resolve", "resolveSibling"]
      ) and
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

/**
 * Holds if `cond` (a boolean condition, possibly negated or conjunctively
 * combined) validates `checked` in such a way that continuing execution when
 * `cond` evaluates to `safeBranch` is safe with respect to path traversal.
 */
private predicate validatesPath(Guard cond, Expr checked, boolean safeBranch) {
  // Reject path traversal segments in the entry name itself.
  exists(MethodCall mc |
    mc = cond and
    checked = mc.getQualifier().getUnderlyingExpr() and
    mc.getMethod().getDeclaringType().getAnAncestor() instanceof TypeString and
    mc.getMethod().getName() = "contains" and
    mc.getAnArgument().(StringLiteral).getValue().matches("%..%") and
    safeBranch = false
  )
  or
  // Compare a canonicalized / normalized path against a trusted prefix.
  exists(MethodCall cmp, MethodCall norm |
    cmp = cond and
    cmp.getMethod().getName() = ["startsWith", "equals", "equalsIgnoreCase"] and
    checked = cmp.getQualifier().getUnderlyingExpr() and
    norm.getMethod().getName() =
      ["getCanonicalPath", "getCanonicalFile", "getAbsolutePath", "getAbsoluteFile", "toRealPath",
       "normalize", "toAbsolutePath"] and
    (
      checked = norm.getUnderlyingExpr()
      or
      TaintTracking::localTaint(DataFlow::exprNode(norm), DataFlow::exprNode(checked))
    ) and
    safeBranch = true
  )
  or
  exists(LogNotExpr l |
    l = cond and
    validatesPath(l.getExpr().(Guard), checked, safeBranch.booleanNot())
  )
  or
  exists(AndLogicalExpr a |
    a = cond and
    safeBranch = true and
    (
      validatesPath(a.getLeftOperand().(Guard), checked, true)
      or
      validatesPath(a.getRightOperand().(Guard), checked, true)
    )
  )
  or
  exists(OrLogicalExpr o |
    o = cond and
    safeBranch = false and
    (
      validatesPath(o.getLeftOperand().(Guard), checked, false)
      or
      validatesPath(o.getRightOperand().(Guard), checked, false)
    )
  )
}

/** Holds if a traversal check on the value reaching `sink` dominates the sink. */
private predicate guardValidatesSinkValue(DataFlow::Node source, DataFlow::Node sink) {
  exists(Guard g, Expr checked, boolean safeBranch, BasicBlock sinkBB |
    sinkBB = sink.asExpr().getBasicBlock() and
    validatesPath(g, checked, safeBranch) and
    g.controls(sinkBB, safeBranch) and
    (
      // The check is applied to the entry name itself (or a value derived from it).
      source.asExpr().getUnderlyingExpr() = checked.getUnderlyingExpr()
      or
      TaintTracking::localTaint(source, DataFlow::exprNode(checked))
      or
      // The check is applied to a File/Path that was built from the entry name.
      exists(ClassInstanceExpr fileCtor, Expr arg |
        isPathWritingType(fileCtor.getConstructedType()) and
        arg = fileCtor.getAnArgument() and
        (
          source.asExpr().getUnderlyingExpr() = arg.getUnderlyingExpr()
          or
          TaintTracking::localTaint(source, DataFlow::exprNode(arg))
        ) and
        TaintTracking::localTaint(DataFlow::exprNode(fileCtor), DataFlow::exprNode(checked))
      )
    )
  )
}

/** Propagation of taint through standard path building and wrapping APIs. */
private predicate pathBuildingStep(DataFlow::Node n1, DataFlow::Node n2) {
  // `new File(parent, child)` carries the taint of its arguments to the File object.
  exists(ClassInstanceExpr c |
    isPathWritingType(c.getConstructedType()) and
    n1.asExpr() = c.getAnArgument() and
    n2.asExpr() = c
  )
  or
  // Path concatenation / creation: `root.resolve(name)`, `Paths.get(root, name)`, ...
  exists(MethodCall mc |
    n1.asExpr() = mc.getAnArgument() and
    n2.asExpr() = mc and
    (
      (mc.getMethod().getDeclaringType().getAnAncestor().hasQualifiedName("java.nio.file", "Path") and
       mc.getMethod().getName() = ["resolve", "resolveSibling"])
      or
      (mc.getMethod().getDeclaringType().hasQualifiedName("java.nio.file", "Paths") and
       mc.getMethod().getName() = "get")
      or
      (mc.getMethod().getDeclaringType().getAnAncestor().hasQualifiedName("java.nio.file", "FileSystem") and
       mc.getMethod().getName() = "getPath")
    )
  )
  or
  // Conversions between File, Path and their string representations.
  exists(MethodCall mc |
    n1.asExpr() = mc.getQualifier() and
    n2.asExpr() = mc and
    mc.getMethod().getName() =
      ["toPath", "toFile", "toString", "getPath", "getAbsolutePath", "getCanonicalPath", "normalize",
       "toAbsolutePath", "toRealPath", "getAbsoluteFile", "getCanonicalFile"] and
    isPathWritingType(mc.getMethod().getDeclaringType())
  )
}

module ZipSlipConfig implements DataFlow::ConfigSig {
  predicate isSource(DataFlow::Node source) { source instanceof ArchiveEntryNameSource }

  predicate isSink(DataFlow::Node sink) { sink instanceof FilePathSink }

  predicate isBarrier(DataFlow::Node sanitizer) { sanitizer instanceof PathInjectionSanitizer }

  predicate isAdditionalFlowStep(DataFlow::Node n1, DataFlow::Node n2) {
    pathBuildingStep(n1, n2)
  }
}

module ZipSlipFlow = TaintTracking::Global<ZipSlipConfig>;

import ZipSlipFlow::PathGraph

from ZipSlipFlow::PathNode source, ZipSlipFlow::PathNode sink
where
  ZipSlipFlow::flowPath(source, sink) and
  not guardValidatesSinkValue(source.getNode(), sink.getNode())
select sink.getNode(), source, sink,
  "Archive entry name is used to build the destination path without verifying that the " +
    "result stays inside the extraction directory; a crafted entry name (e.g. '../../evil') " +
    "can write files outside of it."
