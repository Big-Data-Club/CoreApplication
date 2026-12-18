package com.example.demo.controller;

import com.example.demo.dto.SeminarConfirmationRequest;
import com.example.demo.service.email.EmailService;
import jakarta.validation.Valid;
import lombok.RequiredArgsConstructor;
import lombok.extern.slf4j.Slf4j;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.http.HttpStatus;
import org.springframework.http.ResponseEntity;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestBody;
import org.springframework.web.bind.annotation.RequestHeader;
import org.springframework.web.bind.annotation.RequestMapping;
import org.springframework.web.bind.annotation.RestController;

import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.Map;
import java.util.regex.Pattern;

/**
 * Internal bridge used by the Next.js form handler after Google Sheets accepts
 * a seminar registration. Protected by a shared internal secret.
 */
@RestController
@RequestMapping("/api/internal/forms")
@RequiredArgsConstructor
@Slf4j
public class FormConfirmationController {

    private static final Pattern EMAIL_PATTERN = Pattern.compile("^[^\\s@]+@[^\\s@]+\\.[^\\s@]+$");

    private final EmailService emailService;

    @Value("${ai-service.api.secret}")
    private String internalServiceSecret;

    @PostMapping("/seminar-confirmation")
    public ResponseEntity<Map<String, String>> sendSeminarConfirmation(
            @RequestHeader(value = "X-Internal-Service-Secret", required = false) String providedSecret,
            @Valid @RequestBody SeminarConfirmationRequest request) {

        if (providedSecret == null || !MessageDigest.isEqual(
                internalServiceSecret.getBytes(StandardCharsets.UTF_8),
                providedSecret.getBytes(StandardCharsets.UTF_8))) {
            log.warn("Rejected seminar confirmation request with an invalid internal secret");
            return ResponseEntity.status(HttpStatus.FORBIDDEN)
                    .body(Map.of("message", "Forbidden"));
        }

        String email = request.email() == null ? "" : request.email().trim();
        String fullName = request.fullName() == null ? "" : request.fullName().trim();
        if (email.isEmpty() || email.length() > 254 || !EMAIL_PATTERN.matcher(email).matches()
                || fullName.isEmpty() || fullName.length() > 120) {
            return ResponseEntity.badRequest()
                    .body(Map.of("message", "Invalid confirmation request"));
        }

        emailService.sendSeminarConfirmationAsync(
                email,
                fullName,
                request.eventTitle(),
                request.sessions(),
                request.lang());
        log.info("Queued seminar confirmation email for {}", email);
        return ResponseEntity.accepted().body(Map.of("message", "Seminar confirmation email queued"));
    }
}
