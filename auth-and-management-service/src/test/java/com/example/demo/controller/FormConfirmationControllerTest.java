package com.example.demo.controller;

import com.example.demo.service.email.EmailService;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.extension.ExtendWith;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import org.springframework.context.annotation.Import;
import org.springframework.test.context.ContextConfiguration;
import org.springframework.test.context.TestPropertySource;
import org.springframework.test.context.junit.jupiter.SpringExtension;
import org.springframework.test.context.web.WebAppConfiguration;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;
import org.springframework.web.context.WebApplicationContext;
import org.springframework.web.servlet.config.annotation.EnableWebMvc;

import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.reset;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.verifyNoInteractions;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

@ExtendWith(SpringExtension.class)
@ContextConfiguration(classes = FormConfirmationControllerTest.Config.class)
@WebAppConfiguration
@TestPropertySource(properties = "ai-service.api.secret=test-internal-secret")
class FormConfirmationControllerTest {

    @Configuration
    @EnableWebMvc
    @Import(FormConfirmationController.class)
    static class Config {
        @Bean
        EmailService emailService() {
            return mock(EmailService.class);
        }
    }

    @Autowired
    WebApplicationContext context;

    @Autowired
    EmailService emailService;

    MockMvc mvc;

    @BeforeEach
    void setup() {
        reset(emailService);
        mvc = MockMvcBuilders.webAppContextSetup(context).build();
    }

    @Test
    void rejectsMissingOrInvalidSecret() throws Exception {
        String body = """
                {"email":"student@hcmut.edu.vn","fullName":"Nguyen Van A","eventTitle":"Green AI","sessions":"Seminar","lang":"vi"}
                """;

        mvc.perform(post("/api/internal/forms/seminar-confirmation")
                        .contentType("application/json")
                        .content(body))
                .andExpect(status().isForbidden());

        mvc.perform(post("/api/internal/forms/seminar-confirmation")
                        .header("X-Internal-Service-Secret", "wrong-secret")
                        .contentType("application/json")
                        .content(body))
                .andExpect(status().isForbidden());

        verifyNoInteractions(emailService);
    }

    @Test
    void queuesConfirmationEmailWithValidSecret() throws Exception {
        String body = """
                {"email":"student@hcmut.edu.vn","fullName":"Nguyen Van A","eventTitle":"Green AI","sessions":"Seminar & Workshop","lang":"vi"}
                """;

        mvc.perform(post("/api/internal/forms/seminar-confirmation")
                        .header("X-Internal-Service-Secret", "test-internal-secret")
                        .contentType("application/json")
                        .content(body))
                .andExpect(status().isAccepted())
                .andExpect(jsonPath("$.message").value("Seminar confirmation email queued"));

        verify(emailService).sendSeminarConfirmationAsync(
                "student@hcmut.edu.vn",
                "Nguyen Van A",
                "Green AI",
                "Seminar & Workshop",
                "vi");
    }

    @Test
    void rejectsInvalidEmailPayload() throws Exception {
        String badEmail = """
                {"email":"not-an-email","fullName":"Nguyen Van A"}
                """;
        String blankName = """
                {"email":"student@hcmut.edu.vn","fullName":"   "}
                """;

        mvc.perform(post("/api/internal/forms/seminar-confirmation")
                        .header("X-Internal-Service-Secret", "test-internal-secret")
                        .contentType("application/json")
                        .content(badEmail))
                .andExpect(status().isBadRequest());

        mvc.perform(post("/api/internal/forms/seminar-confirmation")
                        .header("X-Internal-Service-Secret", "test-internal-secret")
                        .contentType("application/json")
                        .content(blankName))
                .andExpect(status().isBadRequest());

        verifyNoInteractions(emailService);
    }
}
