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
import java.util.jar.JarEntry;
import java.util.jar.JarFile;

/**
 * Archive unpacking helper.
 */
public class VarVS1_Variant {

	private static final int CHUNK = 1024 * 8;

	public static void expandArchive(String archivePath, String targetFolder) throws IOException {
		JarFile archive = null;
		try {
			archive = new JarFile(new File(archivePath));

			String rootDir = targetFolder;
			new File(rootDir).mkdir();

			Enumeration<JarEntry> members = archive.entries();
			while (members.hasMoreElements()) {
				JarEntry member = members.nextElement();
				String memberName = member.getName();

				File target = new File(rootDir, memberName);
				File targetParent = target.getParentFile();

				targetParent.mkdirs();

				if (!member.isDirectory()) {
					drainMember(archive, member, target);
				}
			}
		} finally {
			release(archive);
		}
	}

	private static void drainMember(JarFile archive, JarEntry member, File target) throws IOException {
		InputStream source = null;
		OutputStream sink = null;
		try {
			source = new BufferedInputStream(archive.getInputStream(member));
			int read;
			byte[] chunk = new byte[CHUNK];

			FileOutputStream fileSink = new FileOutputStream(target);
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
