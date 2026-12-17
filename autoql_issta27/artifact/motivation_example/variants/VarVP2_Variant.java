package com.alibaba.oneagent.utils;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.Closeable;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.ArrayList;
import java.util.Enumeration;
import java.util.List;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * Unpacks a bundled archive into a destination directory.
 */
public class VarVP2_Variant {

	private static final int CHUNK = 1024 * 8;

	public static void unpack(String archivePath, String destinationRoot) throws IOException {
		ZipFile archive = null;
		try {
			archive = new ZipFile(new File(archivePath));

			new File(destinationRoot).mkdir();

			Enumeration<? extends ZipEntry> members = archive.entries();
			while (members.hasMoreElements()) {
				ZipEntry member = members.nextElement();

				List<String> segments = new ArrayList<String>();
				segments.add(member.getName());
				StringBuilder builder = new StringBuilder(destinationRoot);
				builder.append(File.separator);
				builder.append(segments.get(0));
				String resolvedName = builder.toString();

				File destination = new File(resolvedName);
				File destinationParent = destination.getParentFile();
				destinationParent.mkdirs();

				if (!member.isDirectory()) {
					copyBytes(archive, member, destination);
				}
			}
		} finally {
			release(archive);
		}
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
