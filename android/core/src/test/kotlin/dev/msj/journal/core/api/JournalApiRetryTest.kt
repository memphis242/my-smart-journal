package dev.msj.journal.core.api

import kotlinx.coroutines.runBlocking
import mockwebserver3.MockResponse
import mockwebserver3.SocketEffect
import org.junit.Test
import java.util.concurrent.TimeUnit
import kotlin.test.assertEquals
import kotlin.test.assertNotNull
import kotlin.test.assertTrue

internal class JournalApiRetryTest : ApiTestBase() {
    @Test
    fun `retry uses authenticated POST with one encoded job segment and preserves the mount`() =
        runBlocking {
            val mounted = JournalApiClient(serverUrlFor(server, "/journal"), TEST_TOKEN, testClient())
            server.enqueueJson(
                """{"id":"job/1?x#%","kind":"review","status":"queued","created_at":"2026-12-19T00:00:00Z"}""",
            )
            val job = mounted.retryJob("job/1?x#%")
            assertEquals("queued", job.status)
            assertEquals("job/1?x#%", job.id)
            val request = assertNotNull(server.takeRequest(5, TimeUnit.SECONDS))
            assertEquals("POST", request.method)
            assertEquals("/journal/api/v1/jobs/job%2F1%3Fx%23%25/retry", request.url.encodedPath)
            assertEquals("Bearer $TEST_TOKEN", request.headers["Authorization"])
            assertTrue(request.url.query == null)
            assertEquals(1, server.requestCount)
        }

    @Test
    fun `retry preserves the server conflict detail`() {
        server.enqueueProblem(
            409,
            "Conflict",
            "Only failed jobs for the current entry revision can be retried",
            "CONFLICT",
        )
        val error = failure { api.retryJob("job-1") }
        error.assertCode("CONFLICT", ErrorKind.HTTP, Delivery.RECEIVED)
        assertTrue(error.message.contains("current entry revision"))
        assertEquals("/jobs/job-1/retry", error.path)
    }

    @Test
    fun `retry refuses empty and dot job identifiers before sending`() {
        for (jobId in listOf("", ".", "..")) {
            val error = failure { api.retryJob(jobId) }
            error.assertCode("RESPONSE_INVALID", ErrorKind.RESPONSE, Delivery.NOT_SENT)
        }
        assertEquals(0, server.requestCount)
    }

    @Test
    fun `retry does not replay a POST whose response is lost`() {
        server.enqueue(MockResponse.Builder().onResponseStart(SocketEffect.CloseSocket()).build())
        server.enqueueJson(
            """{"id":"job-1","kind":"cleanup","status":"queued","created_at":"2026-12-19"}""",
        )
        val error = failure { api.retryJob("job-1") }
        assertEquals(Delivery.MAYBE_SENT, error.delivery)
        assertEquals(1, server.requestCount)
    }

    @Test
    fun `retry rejects a malformed success response`() {
        server.enqueueJson("""{"requested":true}""")
        val error = failure { api.retryJob("job-1") }
        error.assertCode("RESPONSE_INVALID", ErrorKind.RESPONSE, Delivery.RECEIVED)
    }
}
