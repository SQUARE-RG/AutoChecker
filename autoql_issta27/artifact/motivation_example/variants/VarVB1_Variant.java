package com.alibaba.oneagent.utils;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.Closeable;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.nio.file.Path;
import java.util.Enumeration;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * Unpacks a bundled archive strictly below a destination directory.
 */
public class VarVB1_Variant {

	private static final int CHUNK = 1024 * 8;

	public static void unpack(String archivePath, String destinationRoot) throws IOException {
		ZipFile archive = null;
		try {
			archive = new ZipFile(new File(archivePath));

			File destinationRootFile = new File(destinationRoot);
			destinationRootFile.mkdir();
			Path basePath = destinationRootFile.toPath().normalize();

			Enumeration<? extends ZipEntry> members = archive.entries();
			while (members.hasMoreElements()) {
				ZipEntry member = members.nextElement();

				File destination = resolveWithin(basePath, member.getName());
				File destinationParent = destination.getParentFile();
				if (destinationParent != null) {
					destinationParent.mkdirs();
				}

				if (!member.isDirectory()) {
					copyBytes(archive, member, destination);
				}
			}
		} finally {
			release(archive);
		}
	}

	/**
	 * Resolves {@code memberName} against {@code basePath} and rejects any result
	 * that escapes the extraction root.
	 */
	private static File resolveWithin(Path basePath, String memberName) throws IOException {
		Path resolved = basePath.resolve(memberName).normalize();
		if (!resolved.startsWith(basePath)) {
			throw new IOException("archive member escapes extraction root: " + memberName);
		}
		return resolved.toFile();
	}

	private static void copyBytes(ZipFile archive, ZipEntry member, File destination) throws IOException {
		InputStream source = null;
		OutputStream sink = null;
		try {
			source = new BufferedInputStream(archive.getInputStream(member));
			int read;
			byte[] chunk = new byte[CHUNK];

			FileOutputStream fileSink = new FileOutputStream(destination);
			sink = new BufferedOutputStream(fileSink, CHUNK);

			while ((read = source.read(chunk, 0, CHUNK)) != -1) {
				sink.write(chunk, 0, read);
			}
			sink.flush();
		} finally {
			release(sink);
			release(source);
		}
	}

	private static void release(Closeable resource) {
		try {
			if (resource != null) {
				resource.close();
			}
		} catch (IOException ignored) {
			// nothing useful to do here
		}
	}
}
