"use client";

import {
  Alert,
  AlertIcon,
  Box,
  Button,
  Card,
  CardBody,
  Center,
  FormControl,
  FormLabel,
  Heading,
  Input,
  Stack,
  Text,
  useColorModeValue,
} from "@chakra-ui/react";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { login } from "@/lib/api";

export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("demo");
  const [password, setPassword] = useState("demo");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const pageBg = useColorModeValue("gray.50", "gray.900");
  const mutedText = useColorModeValue("gray.500", "gray.400");

  async function onSubmit(event: React.FormEvent) {
    event.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await login(username, password);
      router.push("/");
    } catch (err) {
      setError(err instanceof Error ? err.message : "Login failed");
    } finally {
      setBusy(false);
    }
  }

  return (
    <Center minH="100vh" bg={pageBg}>
      <Card w="sm" shadow="md">
        <CardBody>
          <form onSubmit={onSubmit}>
            <Stack spacing={4}>
              <Box>
                <Heading size="md">ejobby</Heading>
                <Text fontSize="sm" color={mutedText}>
                  Sign in to submit and monitor jobs
                </Text>
              </Box>

              {error && (
                <Alert status="error" fontSize="sm" borderRadius="md">
                  <AlertIcon />
                  {error}
                </Alert>
              )}

              <FormControl>
                <FormLabel fontSize="sm">Username</FormLabel>
                <Input
                  value={username}
                  onChange={(e) => setUsername(e.target.value)}
                  autoComplete="username"
                />
              </FormControl>

              <FormControl>
                <FormLabel fontSize="sm">Password</FormLabel>
                <Input
                  type="password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  autoComplete="current-password"
                />
              </FormControl>

              <Button type="submit" colorScheme="blue" isLoading={busy}>
                Sign in
              </Button>
            </Stack>
          </form>
        </CardBody>
      </Card>
    </Center>
  );
}
