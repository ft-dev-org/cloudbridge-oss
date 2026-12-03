// SPDX-FileCopyrightText: 2026 CloudBridge contributors
// SPDX-License-Identifier: AGPL-3.0-only

package app.cloudbridge.android.core.network

import okhttp3.ConnectionPool
import okhttp3.ConnectionSpec
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.tls.HandshakeCertificates
import okhttp3.tls.HeldCertificate
import org.junit.Assert.fail
import org.junit.Test
import java.net.InetAddress
import java.util.concurrent.TimeUnit
import javax.net.SocketFactory

/**
 * DIAGNOSTIC ONLY (draft PR, never merged). Repeats the pinned health probe from
 * HubPathSelectorTest.probe_okOnPinnedHub_usesThePathSocketFactory_andSendsNoToken with the same client
 * configuration as PinnedHealthProber, but records the exception and elapsed time of every failure.
 */
class PinnedProbeDiagnosticTest {
    private val hubCa = HeldCertificate.Builder().certificateAuthority(0).commonName("CloudBridge Test CA").build()

    private fun server(): MockWebServer {
        val leaf = HeldCertificate.Builder().commonName("hub").addSubjectAlternativeName("localhost")
            .addSubjectAlternativeName("127.0.0.1").signedBy(hubCa).build()
        return MockWebServer().apply {
            useHttps(HandshakeCertificates.Builder().heldCertificate(leaf).build().sslSocketFactory(), false)
            start(InetAddress.getByName("127.0.0.1"), 0)
        }
    }

    private fun attempt(timeoutMs: Long): String? {
        val s = server()
        try {
            s.enqueue(MockResponse().setBody("""{"ok":true}"""))
            val tm = CaPinning.pinnedTrustManager(hubCa.certificate.encoded, CaPinning.sha256Hex(hubCa.certificate.encoded))
            val client = OkHttpClient.Builder()
                .sslSocketFactory(CaPinning.sslContextFor(tm).socketFactory, tm)
                .connectionSpecs(listOf(ConnectionSpec.RESTRICTED_TLS, ConnectionSpec.MODERN_TLS))
                .socketFactory(SocketFactory.getDefault())
                .connectionPool(ConnectionPool(0, 1, TimeUnit.MILLISECONDS))
                .retryOnConnectionFailure(false)
                .connectTimeout(timeoutMs, TimeUnit.MILLISECONDS)
                .readTimeout(timeoutMs, TimeUnit.MILLISECONDS)
                .callTimeout(timeoutMs + 1_000, TimeUnit.MILLISECONDS)
                .build()
            val req = Request.Builder().url("https://127.0.0.1:${s.port}/healthz").header("Connection", "close").build()
            val t0 = System.nanoTime()
            return try {
                client.newCall(req).execute().use { r ->
                    if (r.code == 200) null else "HTTP ${r.code}"
                }
            } catch (e: Exception) {
                val ms = (System.nanoTime() - t0) / 1_000_000
                generateSequence<Throwable>(e) { it.cause }.take(4)
                    .joinToString(" <- ") { "${it.javaClass.name}: ${it.message}" } + " after ${ms} ms"
            }
        } finally {
            s.shutdown()
        }
    }

    @Test
    fun repeatPinnedProbe() {
        val report = StringBuilder()
        var failures = 0
        for (timeout in listOf(2_000L, 10_000L)) {
            repeat(40) { i ->
                attempt(timeout)?.let { failures++; report.append("timeout=$timeout run=$i: $it\n") }
            }
        }
        println("PinnedProbeDiagnostic: $failures failures of 80\n$report")
        if (failures > 0) fail("PinnedProbeDiagnostic: $failures failures of 80\n$report")
    }
}
