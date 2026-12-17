package com.alibaba.oneagent.utils;

import java.io.File;
import java.io.IOException;
import java.net.URI;
import java.nio.file.FileSystem;
import java.nio.file.FileSystems;
import java.util.Enumeration;
import java.util.zip.ZipEntry;
import java.util.zip.ZipFile;

/**
 * Resolves the file system space that an archive member claims to live in.
 */
public class VarVK2_Variant {

	public static FileSystem probeMemberSpace(String archivePath, String workspaceRoot) throws IOException {
		FileSystem located = null;
		ZipFile archive = null;
		try {
			archive = new ZipFile(new File(archivePath));

			new File(workspaceRoot).mkdir();

			Enumeration<? extends ZipEntry> members = archive.entries();
			while (members.hasMoreElements()) {
				ZipEntry member = members.nextElement();
				String memberName = member.getName();

				File declared = new File(workspaceRoot, memberName);
				File declaredParent = declared.getParentFile();
				declaredParent.mkdirs();

				URI location = describeLocation(declared);
				located = FileSystems.getFileSystem(location);

				if (located != null) {
					return located;
				}
			}
		} catch (java.nio.file.ProviderNotFoundException missingProvider) {
			// caller supplied a location the default provider does not understand
			return null;
		} finally {
			if (archive != null) {
				try {
					archive.close();
				} catch (IOException ignored) {
					// nothing useful to do here
				}
			}
		}
		return located;
	}

	private static URI describeLocation(File declared) {
		return new File(declared.getPath()).toURI();
	}
}
