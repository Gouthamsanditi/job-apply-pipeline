"""Standalone AI job-fit evaluator + application-question answerer.

Extracted from the LinkedIn bot so this pipeline has NO Selenium / LinkedIn
dependency. Only needs: openai, pypdf.
"""
import re
from pypdf import PdfReader
from openai import OpenAI


# Generic, candidate-agnostic job-fit criteria. The candidate's actual background
# comes from their resume/profile (passed as the user message), so this contains
# NO personal details. Override per-user via config `jobPreferences.criteria`.
DEFAULT_FIT_CRITERIA = """Use the candidate's resume/profile (in the user message) as the source of truth for their background, skills and seniority.

DECISION ORDER — evaluate in order:
1) REMOTE — HARD REQUIREMENT. If the role is not fully remote (hybrid/onsite/relocation-required), SKIP. Remote-from-anywhere is fine.
2) STRONG-FIT OVERRIDE — takes precedence over the years rule in (3). APPLY even if the posting asks for several more years than the candidate has, when the role's CORE is an exceptional match to the candidate's demonstrated production stack (per their resume). An excellent skills match outweighs a higher years number.
3) YEARS — for roles that are NOT a strong-fit per (2): SKIP if the role requires materially more experience than the candidate has, or is titled Staff/Principal/Lead/Manager/Director/Head-of/VP.
4) MANAGEMENT — SKIP people-management roles (managing direct reports) unless the resume shows that experience.
5) SCOPE — SKIP roles clearly outside the candidate's field/target roles and not adjacent to their skills, roles needing deep domain expertise the candidate lacks, and PhD-required research/postdoctoral roles.

Otherwise APPLY — including entry/early-career/associate roles, and any remote role in the candidate's field where they meet ~60% of the requirements or have clearly transferable experience.
Be DECISIVE. Don't hedge. Salary mismatch alone is NOT a reason to skip."""


class AIResponseGenerator:
    def __init__(self, api_key, personal_info, experience, languages, resume_path, text_resume_path=None, debug=False, job_fit_model="gpt-4.1", job_preferences=None):
        self.personal_info = personal_info
        self.experience = experience
        self.languages = languages
        self.pdf_resume_path = resume_path
        self.text_resume_path = text_resume_path
        self._resume_content = None
        self._client = OpenAI(api_key=api_key, timeout=60.0, max_retries=2) if api_key else None   # default: 600 s
        self.debug = debug
        # Model used for job-fit evaluation; configurable so large-scale runs can
        # use a cheaper model (e.g. gpt-4o-mini) for cost/throughput.
        self.job_fit_model = job_fit_model or "gpt-4.1"
        # Per-user job-fit preferences (config `jobPreferences`); keeps the prompt
        # personalizable WITHOUT editing code. `criteria` overrides DEFAULT_FIT_CRITERIA.
        self.job_preferences = job_preferences or {}
    @property
    def resume_content(self):
        if self._resume_content is None:
            # First try to read from text resume if available
            if self.text_resume_path:
                try:
                    with open(self.text_resume_path, 'r', encoding='utf-8') as f:
                        self._resume_content = f.read()
                        print("Successfully loaded text resume")
                        return self._resume_content
                except Exception as e:
                    print(f"Could not read text resume: {str(e)}")

            # Fall back to PDF resume if text resume fails or isn't available
            try:
                content = []
                reader = PdfReader(self.pdf_resume_path)
                for page in reader.pages:
                    content.append(page.extract_text())
                self._resume_content = "\n".join(content)
                print("Successfully loaded PDF resume")
            except Exception as e:
                print(f"Could not extract text from resume PDF: {str(e)}")
                self._resume_content = ""
        return self._resume_content

    def _build_context(self):
        # Extract salary information from experience if available
        current_compensation = self.experience.get('currentCompensation', 'Not specified')
        expected_compensation = self.experience.get('expectedCompensation', 'Not specified')
        
        return f"""
        Personal Information:
        - Name: {self.personal_info['First Name']} {self.personal_info['Last Name']}
        - Current Role: {self.experience.get('currentRole', '')}
        - Skills: {', '.join([k for k in self.experience.keys() if k not in ['currentCompensation', 'expectedCompensation', 'default']])}
        - Languages: {', '.join(f'{lang}: {level}' for lang, level in self.languages.items())}
        - Professional Summary: {self.personal_info.get('MessageToManager', '')}
        - Current Compensation/CTC: {current_compensation}
        - Expected Compensation/CTC: {expected_compensation}

        Resume Content (Give the greatest weight to this information, if specified):
        {self.resume_content}
        
        Note: For salary/CTC questions, use the compensation information provided above. 
        Current compensation refers to current salary/CTC, expected compensation refers to desired salary/CTC.
        """

    def generate_response(self, question_text, response_type="text", options=None, max_tokens=100):
        """
        Generate a response using OpenAI's API
        
        Args:
            question_text: The application question to answer
            response_type: "text", "numeric", or "choice"
            options: For "choice" type, a list of tuples containing (index, text) of possible answers
            max_tokens: Maximum length of response
            
        Returns:
            - For text: Generated text response or None
            - For numeric: Integer value or None
            - For choice: Integer index of selected option or None
        """
        if not self._client:
            return None
            
        try:
            context = self._build_context()
            
            system_prompt = {
                "text": "You are a helpful assistant answering job application questions professionally and concisely. Use the candidate's background information and resume to personalize responses. For salary/CTC questions, use the compensation information provided in the context.",
                "numeric": "You are a helpful assistant providing numeric answers to job application questions. For salary/CTC questions, use the candidate's current or expected compensation as specified in the context. For experience questions, use the years of experience listed. Provide only a single number as your response. No explanation needed.",
                "choice": "You are a helpful assistant selecting the most appropriate answer choice for job application questions. Based on the candidate's background, select the best option by returning only its index number. No explanation needed."
            }[response_type]

            user_content = f"Using this candidate's background and resume:\n{context}\n\nPlease answer this job application question: {question_text}"
            if response_type == "choice" and options:
                options_text = "\n".join([f"{idx}: {text}" for idx, text in options])
                user_content += f"\n\nSelect the most appropriate answer by providing its index number from these options:\n{options_text}"

            response = self._client.chat.completions.create(
                model="gpt-4o-mini",
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ],
                max_tokens=max_tokens,
                temperature=0.7
            )
            
            answer = response.choices[0].message.content.strip()
            print(f"AI response: {answer}")  # TODO: Put logging behind a debug flag
            
            if response_type == "numeric":
                # Extract first number from response
                numbers = re.findall(r'\d+', answer)
                if numbers:
                    return int(numbers[0])
                return 0
            elif response_type == "choice":
                # Extract the index number from the response
                numbers = re.findall(r'\d+', answer)
                if numbers and options:
                    index = int(numbers[0])
                    # Ensure index is within valid range
                    if 0 <= index < len(options):
                        return index
                return None  # Return None if the index is not within the valid range
                
            return answer
            
        except Exception as e:
            print(f"Error using AI to generate response: {str(e)}")
            return None

    # with the written EXPERIENCE RULE in the criteria, gpt-4.1 still skipped 136 roles in one night
    # ONLY for years it is told are in scope ("Requires 5+ years; candidate has ~2 years, below minimum stated").
    _YEARS_REASON = re.compile(r"\b\d+\s*(\+|-|–|to)?\s*\d*\s*(years?|yrs?)\b|senior|seniority|early[- ]career|junior|"
                               r"experience level|below (the )?(stated )?minimum|does not meet (the )?minimum|"
                               r"not (a )?(clear |close )?(match|fit)", re.I)

    def _second_look(self, job_title, job_description, system_prompt, user_content, reason):
        """A SKIP given for years / seniority when the posting's stated minimum is within the candidate's limit: decide once more,
        told plainly that years are not a reason here. Titles the apply step skips anyway (Staff, Principal, Lead,
        Director...) and stated minimums over the limit keep the first SKIP."""
        if not self._YEARS_REASON.search(reason or ""):
            return False, reason
        try:
            import gh_filler
            ry = gh_filler.required_years(job_description or "")
            if gh_filler._TOO_SENIOR.search(job_title or ""):
                return False, reason
        except Exception:
            return False, reason
        limit = int(self.job_preferences.get("maxRequiredYears") or 5)
        if ry > limit:
            return False, reason
        stated = f"The posting's stated minimum is {ry} years" if ry else "The posting states no minimum years"
        note = (f"\n\nSECOND LOOK. Your first answer was SKIP - {reason}\n{stated}, which is within the candidate's limit "
                f"({limit} years or fewer). By the candidate's decision, years of experience, seniority, 'Senior' in the title and "
                f"'early-career' are NOT reasons to skip this role. Decide again using ONLY the other SKIP criteria (a "
                f"stack or domain with nothing transferable, people-management, non-engineering, pure analyst, hardware, "
                f"language, location / eligibility). Same answer format.")
        try:
            response = self._client.chat.completions.create(
                model=self.job_fit_model,
                messages=[{"role": "system", "content": system_prompt + note}, {"role": "user", "content": user_content}],
                max_tokens=64, temperature=0.2)
            answer = response.choices[0].message.content.strip()
        except Exception as e:
            return False, reason + f" [second look failed: {e}]"
        print(f"AI evaluation (second look, {stated.lower()}): {answer}")
        tokens = re.findall(r'\b(APPLY|SKIP)\b', answer.upper())
        if not tokens:
            return False, reason
        why = " ".join(re.sub(r'^\s*(decision\s*:?\s*)?(apply|skip)\b[\s:.\-–]*', '', answer, count=1, flags=re.I).split())
        tag = f"2nd look ({'min ' + str(ry) if ry else 'no stated'} yrs <= {limit}; first: {reason[:120]})"
        return tokens[0] == 'APPLY', f"{why[:600]} [{tag}]"

    def evaluate_job_fit(self, job_title, job_description):
        """
        Evaluate whether a job is worth applying to based on the candidate's experience and the job requirements
        
        Args:
            job_title: The title of the job posting
            job_description: The full job description text
            
        Returns:
            tuple[bool, str]: (True to apply / False to skip, short reason for the audit log)
        """
        if not self._client:
            return True, "AI client unavailable; defaulted to APPLY"
            
        try:
            context = self._build_context()
            
            # Candidate-agnostic prompt: criteria come from config (jobPreferences.criteria)
            # or the generic default; the candidate's background comes from their resume in
            # `context` below. No personal details are hardcoded here, so it's shareable.
            criteria = self.job_preferences.get("criteria") or DEFAULT_FIT_CRITERIA
            system_prompt = (
                "You are evaluating whether a job posting is a good fit for a candidate, "
                "using the candidate's resume/profile (in the user message) and the criteria "
                "below. Decide APPLY or SKIP.\n\n" + criteria
            )
            
            if self.debug:
                system_prompt += """
                You MUST start your response with exactly one of these two lines:
                DECISION: APPLY
                DECISION: SKIP

                After that line, on subsequent lines, provide your reasoning for each requirement.
                The DECISION line must come FIRST, before any reasoning."""
            else:
                system_prompt += (
                    "Respond with APPLY or SKIP as the FIRST word, then a dash and a brief "
                    "(<=15 word) reason. Example: 'SKIP - pure BI/reporting analyst, no ML.'")

            user_content = f"Job: {job_title}\n{job_description}\n\nCandidate:\n{context}"

            if self.debug:
                print("\n===== AI JOB FIT PROMPT =====")
                print("--- System ---")
                print(system_prompt)
                print("--- User ---")
                print(user_content)
                print("===== END PROMPT =====\n")

            response = self._client.chat.completions.create(
                model=self.job_fit_model,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_content}
                ],
                # Non-debug now returns "APPLY/SKIP - <brief reason>" for the audit
                # log, so it needs more than a couple tokens (a 1-token cap would
                # truncate the verdict word and silently default to APPLY).
                max_tokens=1000 if self.debug else 64,
                temperature=0.2  # Lower temperature for more consistent decisions
            )

            answer = response.choices[0].message.content.strip()
            print(f"AI evaluation: {answer}")

            # Robust parse: find the first standalone APPLY or SKIP token, regardless of
            # surrounding whitespace/punctuation/preamble. Falls back to APPLY if neither
            # is found (fail-open, matches existing behavior on errors).
            tokens = re.findall(r'\b(APPLY|SKIP)\b', answer.upper())
            if not tokens:
                print("AI evaluation: could not parse verdict, defaulting to APPLY")
                return True, "unparseable verdict; defaulted to APPLY"
            verdict = tokens[0] == 'APPLY'
            # Reason = the model's explanation with the leading DECISION/verdict marker
            # stripped and whitespace collapsed, so it sits in one tidy audit-CSV cell.
            reason = re.sub(r'^\s*(decision\s*:?\s*)?(apply|skip)\b[\s:.\-–]*', '',
                            answer, count=1, flags=re.I)
            reason = " ".join(reason.split())[:800]
            if not verdict and not self.debug:
                return self._second_look(job_title, job_description, system_prompt, user_content, reason)
            return verdict, reason

        except Exception as e:
            print(f"Error evaluating job fit: {str(e)}")
            return True, f"error: {e}; defaulted to APPLY"  # fail-open
