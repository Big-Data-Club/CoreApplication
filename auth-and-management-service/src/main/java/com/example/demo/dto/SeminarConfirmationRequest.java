package com.example.demo.dto;

import jakarta.validation.constraints.Email;
import jakarta.validation.constraints.NotBlank;
import jakarta.validation.constraints.Size;

/**
 * Trusted server-to-server request to acknowledge a seminar registration
 * while the organizing committee reviews and confirms attendance.
 */
public record SeminarConfirmationRequest(
        @NotBlank @Email @Size(max = 254) String email,
        @NotBlank @Size(max = 120) String fullName,
        @Size(max = 180) String eventTitle,
        @Size(max = 400) String sessions,
        @Size(max = 16) String lang
) {
}
