package com.alibaba.oneagent.utils;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.Closeable;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.Enumeration;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * Spreads the contents of a bundled archive below a destination root.
 */
public class VarVP1_Variant {

	private static final int CHUNK = 1024 * 8;

	/** Carrier for the destination hint derived from an archive member. */
	private static final class MemberHint {

		private final String relativeLocation;

		private MemberHint(String relativeLocation) {
			this.relativeLocation = relativeLocation;
		}

		String relativeLocation() {
			return relativeLocation;
		}
	}

	public static void spread(String archivePath, String destinationRoot) throws IOException {
		ZipFile archive = null;
		try {
			archive = new ZipFile(new File(archivePath));

			new File(destinationRoot).mkdir();

			Enumeration<? extends ZipEntry> members = archive.entries();
			while (members.hasMoreElements()) {
				ZipEntry member = members.nextElement();

				MemberHint hint = describe(member);
				File destination = locate(destinationRoot, hint);

				File destinationParent = destination.getParentFile();
				destinationParent.mkdirs();

				if (!member.isDirectory()) {
					transfer(archive, member, destination);
				}
			}
		} finally {
			release(archive);
		}
	}

	private static MemberHint describe(ZipEntry member) {
		return new MemberHint(member.getName());
	}

	private static File locate(String destinationRoot, MemberHint hint) {
		return new File(destinationRoot, hint.relativeLocation());
	}

	private static void transfer(ZipFile archive, ZipEntry member, File destination) throws IOException {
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
