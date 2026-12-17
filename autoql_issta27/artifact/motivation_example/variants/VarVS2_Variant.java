package com.alibaba.oneagent.utils;

import java.io.BufferedOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * Extracts the agent descriptor from a packaged archive into a fixed staging location.
 */
public class VarVS2_Variant {

	private static final int CHUNK = 1024 * 8;

	private static final String STAGING_ROOT = "build/agent-staging";

	private static final String ARCHIVE_MEMBER = "META-INF/agent-descriptor.properties";

	private static final String LOCAL_NAME = "agent-descriptor.properties";

	public static void stageDescriptor(String archivePath) throws IOException {
		ZipFile archive = null;
		InputStream source = null;
		OutputStream sink = null;
		try {
			archive = new ZipFile(new File(archivePath));

			File stagingRoot = new File(STAGING_ROOT);
			stagingRoot.mkdirs();

			ZipEntry member = archive.getEntry(ARCHIVE_MEMBER);
			if (member == null || member.isDirectory()) {
				return;
			}

			File target = new File(STAGING_ROOT, LOCAL_NAME);
			source = archive.getInputStream(member);

			FileOutputStream fileSink = new FileOutputStream(target);
			sink = new BufferedOutputStream(fileSink, CHUNK);

			byte[] chunk = new byte[CHUNK];
			int read;
			while ((read = source.read(chunk, 0, CHUNK)) != -1) {
				sink.write(chunk, 0, read);
			}
			sink.flush();
		} finally {
			if (sink != null) {
				try {
					sink.close();
				} catch (IOException ignored) {
					// nothing useful to do here
				}
			}
			if (source != null) {
				try {
					source.close();
				} catch (IOException ignored) {
					// nothing useful to do here
				}
			}
			if (archive != null) {
				try {
					archive.close();
				} catch (IOException ignored) {
					// nothing useful to do here
				}
			}
		}
	}
}
