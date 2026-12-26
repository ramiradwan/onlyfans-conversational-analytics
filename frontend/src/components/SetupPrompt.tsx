import { Box, Button } from '@mui/material';
import { Link as RouterLink } from 'react-router-dom';

import { OnboardingAction, OnboardingCard, OnboardingSpot } from './ui/OnboardingCard';

/** Leads to the browser extension while none is connected. The title names what the page then shows. */
export function SetupPrompt({ title }: { title: string }) {
  return (
    <Box data-journey-state="desktop.setup_prompt" data-visual="setup-prompt" sx={{ maxWidth: 560, width: '100%' }}>
      <OnboardingCard title={title} spot={<OnboardingSpot icon="browser" />}
        body="New messages appear in this app once the extension is connected. Full analytics is optional."
        actions={<OnboardingAction><Button component={RouterLink} to="/settings#browser-extension" variant="contained">
          Continue in browser
        </Button></OnboardingAction>} />
    </Box>
  );
}
